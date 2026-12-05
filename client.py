"""DeepSeek server-side web tools in one Chat Completions call.

Declaring ``deepseek_web_search`` / ``deepseek_read_url`` puts the web layer of DeepSeek
Chat inside the model call: the model decides whether to search, opens pages it found and
searches inside them, and answers with citations. Nothing is executed client-side and no
page text is returned - the vendor carries each read page in an encrypted ``signature`` -
so this module produces *answers with sources*, not page content.

Self-contained on purpose: no relative imports, so the test suite and the live acceptance
script can import it from its own path without a plugin host.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
MAX_URLS = 10          # vendor: first 10 distinct URLs of the last user message are considered
TIMEOUT_S = 90        # per attempt; 3 attempts + backoff bounds one call at ~4.5 min
                      # (PluginContext.register_tool exposes no execution_timeout, so the
                      # budget has to live here rather than in the tool registration)
MAX_ATTEMPTS = 3
MIN_TIMEOUT_S = 5
MAX_TIMEOUT_S = 120   # above this a single call can outlive the 420 s tool deadline, and the
                      # await aborts while the worker thread keeps billing the vendor round
MAX_FILES = 3         # a second, bigger document is a second call, not a bigger payload
MAX_FILE_BYTES = 8 * 1024 * 1024      # per file; the vendor answers 413 above its body limit
MAX_FILES_TOTAL_BYTES = 12 * 1024 * 1024
# What the vendor parses into context: PDFs and Office documents, plus images and plain text.
# The purpose decides how: text_recognition gives the model the text only, rich_layout_recognition
# gives it the figures too, user_data is the only purpose plain text/spreadsheets/images accept.
_FILE_MIME: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_FILE_PURPOSE: dict[str, str] = {
    ".pdf": "rich_layout_recognition",
    ".docx": "rich_layout_recognition",
    ".pptx": "rich_layout_recognition",
    ".xlsx": "user_data",
    ".txt": "user_data",
    ".md": "user_data",
    ".csv": "user_data",
    ".png": "user_data",
    ".jpg": "user_data",
    ".jpeg": "user_data",
    ".webp": "user_data",
    ".gif": "user_data",
}
FILES_CACHE = Path(os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
    "hermes", "deepseek-web-tools-files.json"))
FILES_CACHE_MAX_AGE_S = 30 * 86400    # uploads are permanent; a month is a sanity bound, not a TTL
# Attaching a file means its bytes leave this machine for the vendor, so the paths that hold
# credentials are refused outright - a cheap guard that does not depend on remembering.
_REFUSED_PATH_PARTS = ("/.env", "/.ssh/", "/.gnupg/", "/.local/secrets/", "/.password-store/",
                       "/secrets/")
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_DETAIL_LIMIT = 300    # never let a vendor error body flood the context
MAX_IMAGE_URL_CHARS = 8192   # the README promise: a URL longer than this is a mistake, not a page

# Per-page outcomes (url_not_allowed, unavailable) arrive as call-level error codes on a 200,
# never as an HTTP status on POST /chat/completions - so these hints stay about the request.
_ERROR_HINTS: dict[int, str] = {
    400: "request rejected - an unknown parameter, a model_name the vendor does not serve, or a "
         "tool_choice naming a server tool",
    401: "DeepSeek API key missing or invalid",
    402: "DeepSeek account balance too low",
    403: "the request was refused by policy",
    404: "endpoint not found - check the base URL",
    413: "request body too large (image)",
    429: "rate limited",
}


class WebToolsError(RuntimeError):
    """A call that could not produce an answer, with the vendor's reason attached."""


# ─── key + endpoint ──────────────────────────────────────────────────────────

def resolve_api_key() -> str | None:
    """The key Hermes holds for this call, resolved with the caller's profile scope.

    Inside the plugin host this goes through ``agent.secret_scope.get_secret``, which honours
    the turn's profile scope and **raises** ``UnscopedSecretError`` when multiplexing is on and
    no scope is installed. That raise is deliberately not caught: falling back to
    ``os.environ`` here would hand the model call another profile's credential, which is the
    exact failure the scope exists to prevent.

    The ``os.environ`` read survives only for the standalone case - the test suite and
    ``scripts/live_accept.py`` run outside a Hermes host, where ``agent`` is not importable.
    """
    try:
        from agent.secret_scope import get_secret
    except ModuleNotFoundError as exc:
        # Only "there is no Hermes host here" may fall back (standalone tests / live_accept).
        # A transitive ImportError inside a real install is a broken core, not a standalone run,
        # and must not silently degrade into the unscoped read rule 11 bans.
        if (getattr(exc, "name", "") or "") != "agent":   # exact: `agentx` is not the host
            raise
        return os.environ.get("DEEPSEEK_API_KEY") or None
    return get_secret("DEEPSEEK_API_KEY") or None


def key_available() -> bool:
    """``check_fn`` for the tool registry: hide the tool when the key is missing or unscoped."""
    try:
        return resolve_api_key() is not None
    except Exception as exc:
        # Hide the tool on an unscoped read, but say it out loud: in a multiplexed install this
        # is a spawn-site scoping bug, and silence would look like "the key is not configured".
        # Anything else is a real failure and is left to the registry, which logs it fail-closed.
        if type(exc).__name__ == "UnscopedSecretError":
            logger.warning("DEEPSEEK_API_KEY is unscoped here (%s) - hiding web_research", exc)
            return False
        raise


def base_url() -> str:
    """``DEEPSEEK_BASE_URL`` is a test seam and is validated, never trusted blindly.

    Accepting an arbitrary host would hand the bearer key to whoever set the variable, so
    only two shapes pass: the exact origin ``https://api.deepseek.com``, or a loopback host
    (plain http allowed there). Anything else is ignored with a warning that names the
    scheme and host only - the raw value could carry a credential.
    """
    raw = (os.environ.get("DEEPSEEK_BASE_URL") or "").strip()
    if not raw:
        return DEFAULT_BASE_URL
    parts = None
    refuse_reason = "not the exact origin"
    try:
        parts = urllib.parse.urlsplit(raw)
        host = (parts.hostname or "").lower()
        bad_userinfo = bool(parts.username or parts.password)
        clean_tail = not parts.query and not parts.fragment and parts.path in ("", "/")
        exact = (parts.scheme == "https" and host == "api.deepseek.com"
                 and parts.port in (None, 443) and clean_tail and not bad_userinfo)
        loopback = (parts.scheme in ("http", "https") and host in _LOOPBACK_HOSTS
                    and not bad_userinfo)
    except ValueError as exc:               # unparseable URL, or a port urlsplit refuses
        exact = loopback = False
        refuse_reason = f"unparseable: {exc}"
    if not (exact or loopback):
        # Never re-parse: the value may be the unparseable one that just raised, and a second
        # urlsplit would turn "refuse and fall back" into a crash on every call.
        scheme = (parts.scheme or "?") if parts is not None else "unparseable"
        host = (parts.hostname or "?") if parts is not None else "unparseable"
        logger.warning("DEEPSEEK_BASE_URL ignored: %s://%s (%s); using the default endpoint",
                       scheme, host, refuse_reason)
        return DEFAULT_BASE_URL
    return raw.rstrip("/")


# ─── request ─────────────────────────────────────────────────────────────────

def billed_counters(usage: dict[str, Any] | None) -> str:
    """Only ``tool_*`` counters price a request; other ``server_tool_use`` keys are display stats.

    The vendor's usage block is a mixed bag and its vocabulary changes; filtering by prefix keeps
    a future ``tool_*`` counter billable and a future non-billed counter out of "Billed requests".
    """
    return ", ".join(f"{name[len('tool_'):]}={value}"
                     for name, value in sorted((usage or {}).items())
                     if name.startswith("tool_") and isinstance(value, int) and value)


def dedupe_urls(urls: list[str] | None, limit: int | None = MAX_URLS) -> list[str]:
    """Trim, drop empties and de-duplicate, keeping order — the vendor counts the first 10
    *distinct* URLs, so a duplicate would spend a slot the model never gets to use.

    ``limit=None`` returns every distinct page; ``run`` uses that to tell a duplicate from a page
    dropped by the cap, which are different things to report."""
    seen: set[str] = set()
    picked: list[str] = []
    for raw in urls or []:
        url = str(raw).strip()
        key = url.rstrip("/")                       # same page to the vendor, one slot here
        if not url or key in seen:
            continue
        seen.add(key)
        picked.append(url)
        if limit is not None and len(picked) == limit:
            break
    return picked


def clamp_timeout(value: Any, default: int = TIMEOUT_S) -> int:
    """Bound the per-attempt timeout: urlopen rejects 0 and negatives, and a huge value lets a
    call outlive the tool deadline (the vendor round is billed even when the await aborts)."""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return default
    return max(MIN_TIMEOUT_S, min(seconds, MAX_TIMEOUT_S))


def usable_image_url(value: Any) -> str | None:
    """The one URL the vendor is trusted to fetch, or None.

    README promises "an https URL … at most 8192 characters"; a promise the code must keep, or
    a typo becomes a billed round trip and a 400. ``data:image/…`` is accepted because it is not
    a fetch at all.
    """
    url = str(value or "").strip()
    if not url:
        return None
    if len(url) > MAX_IMAGE_URL_CHARS:
        logger.warning("image_url ignored: %d characters, over the %d limit",
                       len(url), MAX_IMAGE_URL_CHARS)
        return None
    if not url.lower().startswith(("https://", "data:image/")):
        logger.warning("image_url ignored: only https:// or a data:image/ URL is accepted")
        return None
    return url


def as_bool(value: Any, *, default: bool = False) -> bool:
    """Coerce a tool argument or setting to a bool, treating "false" as false.

    ``bool("false")`` is True, which would silently turn a one-search call into a deep
    thinking search billed for up to ~20, so string forms are parsed explicitly.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _looks_like_credentials(candidate: str) -> bool:
    """True for the paths nobody should ever hand to a third party, by name or by location."""
    # A Windows host spells the same directory with backslashes: normalise before matching,
    # or C:\Users\x\.local\secrets\key.pdf sails past a guard written for POSIX.
    lowered = candidate.replace("\\", "/").lower()
    if os.path.basename(lowered).startswith(".env"):
        return True
    return any(part in lowered for part in _REFUSED_PATH_PARTS)


def _cache_read(cache_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(cache_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cache_write(cache_path: Path, entries: dict[str, Any]) -> None:
    """Best effort: a cache that cannot be written costs an upload, never a call."""
    try:
        path = Path(cache_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entries, indent=1, sort_keys=True), encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError as exc:
        logger.debug("file cache write failed: %s", exc)


def _safe_filename(filename: str, suffix: str = "") -> str:
    """A name that cannot break the multipart header, keeping the extension it came with.

    The vendor only needs something readable: the real name can carry quotes, CR/LF and
    non-ASCII, and interpolated raw it either truncates the header or injects a new one.
    The stem is folded to ``[A-Za-z0-9._-]``; the suffix is re-appended from the caller,
    because folding a Cyrillic or CJK stem to ``_`` and then stripping dots would send the
    document as ``filename="pdf"`` — no extension at all.
    """
    stem = os.path.basename(filename)
    if suffix and stem.lower().endswith(suffix.lower()):
        stem = stem[: -len(suffix)]
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return f"{cleaned or 'file'}{suffix}"


def _entry_time(entry: Any) -> int:
    """A cache entry's timestamp, 0 when it is corrupt — a bad entry costs an upload, not a call."""
    try:
        return int((entry or {}).get("at") or 0)
    except (AttributeError, TypeError, ValueError):
        return 0


def _multipart(purpose: str, filename: str, mime: str, data: bytes) -> tuple[bytes, str]:
    """The upload body. `purpose` goes BEFORE `file`: the vendor requires that order for documents."""
    boundary = f"----deepseek-webtools-{uuid.uuid4().hex}"
    chunks: list[bytes] = [
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="purpose"\r\n\r\n',
        purpose.encode() + b"\r\n",
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
        f"Content-Type: {mime}\r\n\r\n".encode(),
        data,
        b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def upload_file(
    *,
    filename: str,
    mime: str,
    purpose: str,
    data: bytes,
    key: str,
    base: str | None = None,
    timeout: int = TIMEOUT_S,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> str:
    """POST one file to the vendor's Files API and return its ``file-api-…`` id.

    Documents cannot ride inside the chat request: `file_data` inline is accepted for images
    only, and a PDF sent that way comes back 400. Upload, then reference the id.
    """
    url = f"{(base or base_url()).rstrip('/')}/files"
    body, content_type = _multipart(purpose, _safe_filename(filename,
                                                           os.path.splitext(filename)[1]),
                                    mime, data)
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": content_type, "Authorization": f"Bearer {key}"},
    )
    try:
        with opener(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        hint = _ERROR_HINTS.get(exc.code, "the upload was refused")
        raise WebToolsError(f"upload refused - HTTP {exc.code} ({hint}): "
                            f"{_error_detail(exc)}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WebToolsError(f"upload failed - {type(exc).__name__}: {exc}") from None
    file_id = str(((payload or {}).get("id") or "")).strip()
    if not file_id.startswith("file-"):
        raise WebToolsError("upload returned no file id")
    return file_id


def file_parts(
    paths: list[str] | None,
    *,
    key: str | None = None,
    base: str | None = None,
    timeout: int = TIMEOUT_S,
    max_files: int = MAX_FILES,
    max_bytes: int = MAX_FILE_BYTES,
    max_total: int = MAX_FILES_TOTAL_BYTES,
    opener: Callable[..., Any] = urllib.request.urlopen,
    cache_path: Path | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """Turn local file paths into ``file`` content parts, uploading each one to the Files API.

    A part is ``{"type": "file", "file_id": "file-api-…"}``: the vendor parses uploaded
    documents into the context (``rich_layout_recognition`` keeps figures and tables, not just
    text) and refuses them inline. Uploads are permanent, so the id is cached by content hash and
    purpose — the same PDF asked about twice costs one upload, and a changed file hashes
    differently and is uploaded again.

    Refusals are *reported*, never silent: a skipped file the model cannot see is the difference
    between an answer about the document and a confident answer about nothing. Credential paths
    are refused because attaching a file ships it to a third party, and that decision should never
    be one forgotten path away.
    """
    parts: list[dict[str, str]] = []
    notes: list[str] = []
    total = 0
    now = int(time.time())
    cache_path = Path(cache_path) if cache_path else FILES_CACHE
    cache = _cache_read(cache_path)

    for raw in paths or []:
        path = str(raw).strip()
        if not path:
            continue
        if len(parts) >= max_files:
            notes.append(f"{path} skipped - at most {max_files} files per call")
            continue
        if not os.path.isabs(path):
            notes.append(f"{path} skipped - an absolute path is required")
            continue
        # What actually gets read is the link's *target*: a symlink named innocent.pdf pointing at
        # ~/.local/secrets/key.txt would sail past a check on the string the caller passed, so every
        # policy and filesystem decision below is made on the resolved path.
        target = os.path.realpath(path)
        if _looks_like_credentials(path) or _looks_like_credentials(target):
            notes.append(f"{os.path.basename(path)} skipped - credentials are never attached")
            continue
        lowered = target.lower()
        suffix = os.path.splitext(lowered)[1]
        mime = _FILE_MIME.get(suffix)
        if not mime:
            allowed = ", ".join(sorted(_FILE_MIME))
            notes.append(f"{path} skipped - unsupported type (allowed: {allowed})")
            continue
        try:
            size = os.path.getsize(target)
        except OSError:
            notes.append(f"{path} skipped - not readable")
            continue
        if not os.path.isfile(target):
            notes.append(f"{path} skipped - not a regular file")
            continue
        if size == 0:
            notes.append(f"{path} skipped - empty file")
            continue
        if size > max_bytes:
            notes.append(f"{os.path.basename(path)} skipped - {size} bytes, over the "
                         f"{max_bytes} byte limit for one file")
            continue
        if total + size > max_total:
            notes.append(f"{os.path.basename(path)} skipped - would put the payload over "
                         f"{max_total} bytes")
            continue
        try:
            with open(target, "rb") as handle:
                data = handle.read()
        except OSError:
            notes.append(f"{path} skipped - not readable")
            continue

        purpose = _FILE_PURPOSE.get(suffix, "user_data")
        digest = hashlib.sha256(data).hexdigest()
        cache_key = f"{digest}:{purpose}"
        cached = cache.get(cache_key)
        cached_id = str((cached or {}).get("id") or "") if isinstance(cached, dict) else ""
        file_id = ""
        if cached_id.startswith("file-") and now - _entry_time(cached) < FILES_CACHE_MAX_AGE_S:
            file_id = cached_id
        if not file_id:
            if not key:
                notes.append(f"{os.path.basename(path)} skipped - no API key available to upload it")
                continue
            try:
                file_id = upload_file(filename=os.path.basename(target), mime=mime, purpose=purpose,
                                      data=data, key=key, base=base, timeout=timeout, opener=opener)
            except WebToolsError as exc:
                notes.append(f"{os.path.basename(path)} skipped - {exc}")
                continue
            cache[cache_key] = {"id": file_id, "at": now}
        total += size
        parts.append({"type": "file", "file_id": file_id})

    stale = [k for k, v in cache.items()
             if not isinstance(v, dict) or now - _entry_time(v) >= FILES_CACHE_MAX_AGE_S]
    if stale:
        for key_ in stale:
            cache.pop(key_, None)
        _cache_write(cache_path, cache)
    elif parts:
        _cache_write(cache_path, cache)

    return parts, notes


def build_payload(
    *,
    query: str,
    urls: list[str] | None = None,
    image_url: str | None = None,
    files: list[dict[str, str]] | None = None,
    thinking: bool = False,
    model: str = DEFAULT_MODEL,
    with_read_url: bool = True,
) -> dict[str, Any]:
    """The wire body for one ``web_research`` call.

    URLs are appended to the prompt: ``deepseek_read_url`` only looks at URLs *in* the last
    user message, so a URL that is not in the text is a URL the model never sees. Attached
    files are content parts, not prompt text - the vendor parses them into the context.
    """
    text = query.strip()
    picked = dedupe_urls(urls)
    if picked:
        text = f"{text}\n\nPages to read:\n" + "\n".join(picked)

    content: Any = text
    image = usable_image_url(image_url)
    if image or files:
        content = [{"type": "text", "text": text}]
        if image:
            content.append({"type": "image_url", "image_url": {"url": image}})
        content.extend(files or [])

    tools: list[dict[str, str]] = [{"type": "deepseek_web_search"}]
    if with_read_url:
        tools.append({"type": "deepseek_read_url"})

    return {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "tools": tools,
        "thinking": {"type": "enabled" if thinking else "disabled"},
        "stream": False,
    }


def _error_detail(exc: urllib.error.HTTPError) -> str:
    """The vendor's message, truncated. A body never contains the request's Authorization."""
    try:
        raw = exc.read().decode("utf-8", "replace")
    except Exception:
        return ""
    try:
        parsed = json.loads(raw)
        message = str(((parsed or {}).get("error") or {}).get("message") or "")
        if message:
            return message[:_DETAIL_LIMIT]
    except (ValueError, AttributeError):
        pass
    return raw.strip()[:_DETAIL_LIMIT]


def post(
    payload: dict[str, Any],
    *,
    key: str,
    base: str | None = None,
    timeout: int = TIMEOUT_S,
    opener: Callable[..., Any] = urllib.request.urlopen,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """POST the payload, retrying only what the vendor says is worth retrying."""
    url = f"{(base or base_url()).rstrip('/')}/chat/completions"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_error = "no attempt made"

    for attempt in range(1, MAX_ATTEMPTS + 1):
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        )
        try:
            with opener(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = _error_detail(exc)
            if exc.code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                sleep(min(2 ** (attempt - 1), 4))
                last_error = f"HTTP {exc.code}"
                continue
            hint = _ERROR_HINTS.get(exc.code)
            reason = f"HTTP {exc.code}" + (f" ({hint})" if hint else "")
            raise WebToolsError(f"{reason}: {detail}" if detail else reason) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < MAX_ATTEMPTS:
                sleep(min(2 ** (attempt - 1), 4))
                last_error = f"network error: {exc}"
                continue
            raise WebToolsError(f"network error after {MAX_ATTEMPTS} attempts: {exc}") from exc

    raise WebToolsError(f"request failed: {last_error}")


# ─── response ────────────────────────────────────────────────────────────────

def parse_response(body: dict[str, Any]) -> dict[str, Any]:
    """Flatten a chat-completion with server tools into what a caller can use."""
    choices = body.get("choices") or []
    if not choices:
        # A generation failure arrives as HTTP 200 with {"error": {...}, "usage": {...}}: the
        # vendor's message is the actionable part ("please retry", a content refusal), and the
        # searches that already ran were billed, so it must not be collapsed into "no choices".
        error = body.get("error") or {}
        detail = str(error.get("message") or "").strip() if isinstance(error, dict) else str(error)
        code = error.get("code") if isinstance(error, dict) else None
        reason = f"generation failed{f' ({code})' if code else ''}"
        billed = billed_counters((body.get("usage") or {}).get("server_tool_use"))
        if billed:                                  # a failed generation still billed the round
            detail = f"{detail} (billed: {billed})" if detail else f"billed: {billed}"
        raise WebToolsError(f"{reason}: {detail}" if detail else reason)
    choice = choices[0] or {}
    message = choice.get("message") or {}

    calls: list[dict[str, Any]] = []
    for step in message.get("server_tool_calls") or []:
        for call in (step or {}).get("calls") or []:
            calls.append({
                "kind": (call or {}).get("kind"),
                "tool": (call or {}).get("type"),
                "action": (call or {}).get("action"),
                "status": (call or {}).get("status"),
                "error": (call or {}).get("error"),
                "page": (call or {}).get("page"),
                "sources": (call or {}).get("sources"),
            })

    citations: list[dict[str, Any]] = []
    for annotation in message.get("annotations") or []:
        if (annotation or {}).get("type") != "url_citation":
            continue
        cite = annotation.get("url_citation") or {}
        citations.append({
            "url": cite.get("url"),
            "title": cite.get("title"),
            "start_index": cite.get("start_index"),
            "end_index": cite.get("end_index"),
        })

    return {
        "answer": message.get("content") or "",
        "citations": citations,
        "calls": calls,
        "finish_reason": choice.get("finish_reason"),
        "usage": body.get("usage") or {},
    }


def render(result: dict[str, Any], *, thinking: bool) -> str:
    """The string the agent sees: answer first, then sources, then what the call cost."""
    answer = (result.get("answer") or "").strip()
    parts: list[str] = [answer or "(no answer text returned)"]

    citations = result.get("citations") or []
    if citations:
        lines = []
        for index, cite in enumerate(citations, start=1):
            title = (cite.get("title") or "").strip() or "(untitled)"
            lines.append(f"{index}. {title} - {cite.get('url')}")
        parts.append("Sources:\n" + "\n".join(lines))

    calls = result.get("calls") or []
    if calls:
        counts: dict[str, int] = {}
        for call in calls:
            kind = str(call.get("kind") or "?")
            counts[kind] = counts.get(kind, 0) + 1
        steps = " · ".join(f"{kind} ×{count}" for kind, count in sorted(counts.items()))
        parts.append(f"Server steps: {steps}")

    failures = []
    for call in calls:
        if call.get("status") == "failed":
            code = ((call.get("error") or {}) if isinstance(call.get("error"), dict) else {}).get("code")
            failures.append(f"{call.get('kind') or '?'}: {code or 'failed'}")
    if failures:
        parts.append("Failed calls: " + ", ".join(failures))

    billed = billed_counters((result.get("usage") or {}).get("server_tool_use"))
    if billed:
        parts.append(f"Billed requests: {billed}")

    finish = result.get("finish_reason")
    if finish and finish != "stop":
        parts.append(f"finish_reason: {finish}")

    mode = "deep thinking search" if thinking else "single search step"
    parts.append(f"({mode}; page text is not returned by the vendor - "
                 f"use web_extract when you need to read a page yourself)")
    return "\n\n".join(parts)


# ─── one call end to end ─────────────────────────────────────────────────────

def research(
    query: str,
    *,
    urls: list[str] | None = None,
    image_url: str | None = None,
    files: list[dict[str, str]] | None = None,
    thinking: bool = False,
    model: str = DEFAULT_MODEL,
    with_read_url: bool = True,
    timeout: int = TIMEOUT_S,
    key: str | None = None,
    base: str | None = None,
) -> dict[str, Any]:
    """Run one web_research call and return its parsed result (raises WebToolsError)."""
    resolved = key or resolve_api_key()
    if not resolved:
        raise WebToolsError(
            "DEEPSEEK_API_KEY is not available - set it in the Hermes environment ("
            "`hermes config set` or .env) to use web_research")
    payload = build_payload(query=query, urls=urls, image_url=image_url, files=files,
                            thinking=thinking, model=model, with_read_url=with_read_url)
    body = post(payload, key=resolved, base=base, timeout=timeout)
    return parse_response(body)


def run(args: dict[str, Any], *, thinking_default: bool = False,
        model: str = DEFAULT_MODEL, with_read_url: bool = True,
        timeout: int = TIMEOUT_S) -> str:
    """Tool handler body: validate the arguments, call, render. Never raises."""
    query = (args.get("query") or "").strip()
    if not query:
        return "web_research needs a non-empty `query`."

    if args.get("thinking") is None:
        thinking = thinking_default
    else:
        thinking = as_bool(args.get("thinking"), default=thinking_default)

    urls = args.get("urls") or []
    if isinstance(urls, str):                       # tolerate a bare string
        urls = [urls]
    elif isinstance(urls, dict):                    # a mapping would otherwise iterate its keys
        urls = list(urls.values())
    raw_urls = [str(u).strip() for u in urls if str(u).strip()]
    unique = dedupe_urls(raw_urls, limit=None)
    urls = unique[:MAX_URLS]
    duplicates = len(raw_urls) - len(unique)
    over_cap = len(unique) - len(urls)

    image_url = (args.get("image_url") or "").strip() or None

    raw_files = args.get("files") or []
    if isinstance(raw_files, str):                  # tolerate a bare path
        raw_files = [raw_files]
    elif isinstance(raw_files, dict):               # a mapping would otherwise iterate its keys
        raw_files = list(raw_files.values())
    try:
        upload_key = resolve_api_key()              # documents need an upload before the call
    except Exception as exc:                        # an unscoped read must not crash the turn
        logger.debug("file upload key unavailable: %s", exc)
        upload_key = None
    parts, file_notes = file_parts([str(p) for p in raw_files], key=upload_key,
                                  timeout=clamp_timeout(timeout))

    try:
        result = research(query, urls=urls or None, image_url=image_url, files=parts or None,
                          thinking=thinking, model=model, with_read_url=with_read_url,
                          timeout=clamp_timeout(timeout))
    except WebToolsError as exc:
        return f"web_research failed: {exc}"
    except Exception as exc:                        # never break the agent loop
        logger.debug("web_research unexpected failure: %s", exc)
        return f"web_research failed: {type(exc).__name__}: {exc}"

    text = render(result, thinking=thinking)
    notes = []
    if duplicates:
        notes.append(f"{duplicates} duplicate or blank URL(s) ignored")
    if over_cap:                                    # a different cause: 12 distinct pages, cap 10
        notes.append(f"{over_cap} URL(s) over the vendor's 10-page cap not sent")
    if notes:
        text += f"\n\n({'; '.join(notes)}.)"
    if file_notes:
        text += f"\n\n({'; '.join(file_notes)}.)"
    return text


# ─── OCR (POST /v1/tools/ocr) ────────────────────────────────────────────────
#
# A different route from web_research's ``files``: there the document is parsed into a chat
# context so a model can answer *about* it, here the vendor returns the recognised text page by
# page and it never reaches a model. That is what makes it an OCR - raw output, locatable
# blocks, billed per page instead of per token.

OCR_PATH = "/v1/tools/ocr"
OCR_TEXT = "text_recognition"              # text only; Word/PowerPoint without images is extracted
OCR_LAYOUT = "rich_layout_recognition"     # every file recognised page by page, with boxes
OCR_PURPOSES = (OCR_TEXT, OCR_LAYOUT)
OCR_TIMEOUT_S = 180        # the vendor's own ceiling: 180 s from the start of the upload
OCR_MAX_TIMEOUT_S = 240    # still under the 420 s tool deadline
OCR_MAX_BYTES = 100 * 1024 * 1024          # the vendor answers 413 above 100 MiB
OCR_MAX_PAGES = 1000
OCR_TEXT_LIMIT = 18000     # characters inlined before the full text moves to a file
# The vendor detects the format from the bytes; the extension only supplies the multipart
# Content-Type, so legacy and OOXML Office formats belong here next to the images.
_OCR_MIME: dict[str, str] = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}
# OCR failure modes are not the chat ones: a 408 here means a slow upload, not a slow model.
_OCR_ERROR_HINTS: dict[int, str] = {
    400: "invalid form or purpose, or the file could not be processed",
    401: "DeepSeek API key missing or invalid",
    402: "DeepSeek account balance too low",
    408: "the upload was too slow - it must finish in 120 s with no pause over 30 s",
    413: "file too large - this endpoint accepts up to 100 MiB",
    429: "rate limited - at most 15 recognitions in progress per account",
}


def clamp_ocr_timeout(value: Any, default: int = OCR_TIMEOUT_S) -> int:
    """Bound the OCR timeout at the vendor's 180 s ceiling, raised slightly for the reply."""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return default
    return max(MIN_TIMEOUT_S, min(seconds, OCR_MAX_TIMEOUT_S))


def _ocr_source(path: str, *, max_bytes: int = OCR_MAX_BYTES) -> tuple[str, str, str, bytes]:
    """Validate one local file and return ``(target, basename, mime, data)``.

    Same guard as the Files API path, and for the same reason: the bytes leave this machine for
    a third party, so a credential path is refused on the *resolved* target (a symlink named
    ``report.pdf`` pointing into ``~/.local/secrets`` would otherwise pass). Here a refusal is
    an error rather than a silent skip - an OCR of nothing is worse than no OCR.
    """
    raw = str(path or "").strip()
    if not raw:
        raise WebToolsError("an absolute path to the file to recognise is required")
    if not os.path.isabs(raw):
        raise WebToolsError(f"{raw} is not an absolute path")
    target = os.path.realpath(raw)
    if _looks_like_credentials(raw) or _looks_like_credentials(target):
        raise WebToolsError("credentials are never sent to a third party - refused")
    suffix = os.path.splitext(target.lower())[1]
    mime = _OCR_MIME.get(suffix)
    if not mime:
        allowed = ", ".join(sorted(_OCR_MIME))
        raise WebToolsError(f"unsupported type {suffix or '(none)'} - allowed: {allowed}")
    if not os.path.isfile(target):
        raise WebToolsError(f"{raw} is not a regular file")
    size = os.path.getsize(target)
    if size == 0:
        raise WebToolsError(f"{raw} is empty")
    if size > max_bytes:
        raise WebToolsError(f"{raw} is {size} bytes, over the {max_bytes} byte limit")
    with open(target, "rb") as handle:
        return target, os.path.basename(target), mime, handle.read()


def ocr(
    path: str,
    *,
    purpose: str = OCR_TEXT,
    key: str | None = None,
    base: str | None = None,
    timeout: int = OCR_TIMEOUT_S,
    max_bytes: int = OCR_MAX_BYTES,
    opener: Callable[..., Any] = urllib.request.urlopen,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Recognise one file and return the vendor's page-by-page result (raises WebToolsError)."""
    if purpose not in OCR_PURPOSES:
        raise WebToolsError(f"unknown purpose {purpose!r} - use {OCR_TEXT} or {OCR_LAYOUT}")
    resolved = key or resolve_api_key()
    if not resolved:
        raise WebToolsError("DEEPSEEK_API_KEY is not available - OCR needs the vendor's key")
    target, filename, mime, data = _ocr_source(path, max_bytes=max_bytes)
    body, content_type = _multipart(purpose, _safe_filename(filename,
                                                           os.path.splitext(filename)[1]),
                                    mime, data)
    url = f"{(base or base_url()).rstrip('/')}{OCR_PATH}"
    last_error = "no attempt made"

    for attempt in range(1, MAX_ATTEMPTS + 1):
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": content_type, "Authorization": f"Bearer {resolved}"},
        )
        try:
            with opener(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = _error_detail(exc)
            if exc.code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                sleep(min(2 ** (attempt - 1), 4))
                last_error = f"HTTP {exc.code}"
                continue
            hint = _OCR_ERROR_HINTS.get(exc.code, "the recognition was refused")
            reason = f"HTTP {exc.code} ({hint})"
            raise WebToolsError(f"{reason}: {detail}" if detail else reason) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < MAX_ATTEMPTS:
                sleep(min(2 ** (attempt - 1), 4))
                last_error = f"network error: {exc}"
                continue
            raise WebToolsError(f"network error after {MAX_ATTEMPTS} attempts: {exc}") from None
        # The service keeps the socket alive with newlines before the JSON body, so leading
        # whitespace is normal and json.loads already tolerates it.
        try:
            payload = json.loads(raw or "{}")
        except ValueError:
            raise WebToolsError(f"unparseable response: {raw.strip()[:200]}") from None
        if not isinstance(payload, dict):
            raise WebToolsError("unparseable response: not a JSON object")
        pages = payload.get("pages")
        if not isinstance(pages, list) or not pages:
            error = payload.get("error") or {}
            detail = str(error.get("message") or "").strip() if isinstance(error, dict) else ""
            raise WebToolsError(f"no pages recognised{': ' + detail if detail else ''}")
        return {
            "id": payload.get("id") or "",
            "purpose": payload.get("purpose") or purpose,
            "page_count": payload.get("page_count") or len(pages),
            "pages": [{"index": (page or {}).get("index", position),
                       "text": str((page or {}).get("text") or ""),
                       "finish_reason": (page or {}).get("finish_reason")}
                      for position, page in enumerate(pages)],
            "usage": payload.get("usage") or {},
            "source": target,
        }

    raise WebToolsError(f"request failed: {last_error}")


def render_ocr(result: dict[str, Any], *, limit: int = OCR_TEXT_LIMIT) -> tuple[str, str]:
    """``(inline_text, full_text)``: the head for the context, and everything recognised.

    One page inlines its text alone; several pages get a header per page, because a page number
    is the only handle a caller has on a 300-page scan.
    """
    pages = result.get("pages") or []
    blocks: list[str] = []
    for page in pages:
        body = (page.get("text") or "").strip()
        if page.get("finish_reason") and page["finish_reason"] != "stop":
            body += (f"\n[page {int(page.get('index', 0)) + 1} truncated by the vendor "
                     f"({page['finish_reason']})]")
        blocks.append(body if len(pages) == 1
                      else f"--- page {int(page.get('index', 0)) + 1} ---\n{body}")
    full = "\n\n".join(blocks)
    return full[:limit], full


def _ocr_spill_path(result: dict[str, Any]) -> Path:
    """Where a too-long recognition is written: our own state dir, never a user directory.

    Keyed by the recognition id (or a content hash when the vendor sends none), so two runs of
    the same scan land on the same file instead of littering, and nothing already on disk is
    overwritten blindly - the name is derived, not chosen.
    """
    source = Path(str(result.get("source") or "scan"))
    digest = re.sub(r"[^A-Za-z0-9]+", "", str(result.get("id") or ""))[-12:] or \
        hashlib.sha1(str(source).encode("utf-8")).hexdigest()[:12]
    return FILES_CACHE.parent / "ocr" / f"{_safe_filename(source.name, source.suffix)[:80]}-{digest}.txt"


def run_ocr(args: dict[str, Any], *, purpose: str = OCR_TEXT, timeout: int = OCR_TIMEOUT_S) -> str:
    """Tool handler body for ``ocr_document``: validate, recognise, render. Never raises.

    The write destination is never a caller input: a long recognition is spilled to the derived
    path from :func:`_ocr_spill_path`, so no tool argument can aim a write at a chosen file.
    """
    path = str(args.get("file") or args.get("path") or "").strip()
    if not path:
        return "ocr_document needs `file`: the absolute path of the image or document to read."

    asked = str(args.get("purpose") or "").strip().lower()
    if asked in {"layout", "rich", "rich_layout_recognition"}:
        chosen = OCR_LAYOUT
    elif asked in {"", "text", "text_recognition"}:
        chosen = purpose
    else:
        return (f"ocr_document: unknown purpose {asked!r} - use 'text' (default) or 'layout'.")
    if chosen not in OCR_PURPOSES:
        chosen = OCR_TEXT

    try:
        result = ocr(path, purpose=chosen, timeout=clamp_ocr_timeout(timeout))
    except WebToolsError as exc:
        return f"ocr_document failed: {exc}"
    except Exception as exc:                        # never break the agent loop
        logger.debug("ocr_document unexpected failure: %s", exc)
        return f"ocr_document failed: {type(exc).__name__}: {exc}"

    inline, full = render_ocr(result)
    source = os.path.basename(str(result.get("source") or path))
    pages = int(result.get("page_count") or len(result.get("pages") or []))
    header = f"OCR · {source} · {pages} page{'s' if pages != 1 else ''} · {result.get('purpose')}"
    if chosen == OCR_LAYOUT:
        header += " (layout: text carries <|ref|>/<|box|> tokens, boxes normalised 0-1000)"
    if pages > OCR_MAX_PAGES:
        header += f" [over the vendor's {OCR_MAX_PAGES}-page limit]"

    if len(full) <= len(inline):
        return f"{header}\n\n{full}".rstrip()

    target = _ocr_spill_path(result)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(full + ("" if full.endswith("\n") else "\n"), encoding="utf-8")
        note = f"[full text: {target} - {len(full)} characters; head inlined below]\n\n"
    except OSError as exc:
        note = f"[could not write the full text to {target}: {exc}]\n\n"
    return f"{header}\n\n{note}{inline}".rstrip()

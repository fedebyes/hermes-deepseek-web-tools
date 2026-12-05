# Security

`deepseek-web-tools` runs **in-process** in the Hermes agent host, with the agent's own
permissions. This file states exactly what it can reach, so you can decide before enabling it.

## Blast radius, in one sentence

It registers two tools that make HTTPS requests to `api.deepseek.com` and return text; the only
files it ever opens are the ones you pass in `files` or name in `ocr_document`, the only file it
ever writes is the text of a too-long recognition under its own state directory, it starts no
process, imports nothing dynamic, and cannot act without a tool call from the model.

## Outbound traffic

| Endpoint | When | Credential |
|---|---|---|
| `POST https://api.deepseek.com/chat/completions` | one per `web_research` call | `Authorization: Bearer $DEEPSEEK_API_KEY` |
| `POST https://api.deepseek.com/files` | one per document named in `files`, once per distinct content | same key, same origin |
| `POST https://api.deepseek.com/v1/tools/ocr` | one per `ocr_document` call | same key, same origin |

Nothing else is contacted — no telemetry, no update check, no vendor SDK. The prompt text, any
URLs/images you pass and **the bytes of any file named in `files` or `ocr_document`** are sent to
DeepSeek, which is the point of the tools: treat a query as public content and do not put secrets
in it.

## Local files (`files`)

- Read **only** when a tool call names them: no directory walking, no globbing, no default path.
- Refused before being opened: relative paths, non-regular files, empty files, anything over the
  size caps, unsupported extensions, and every path that looks like a credential store
  (`.env*`, `~/.ssh`, `~/.gnupg`, `~/.local/secrets`, `~/.password-store`, `*/secrets/`). The
  refusal is reported in the answer; nothing is dropped silently.
- Judged by **what will actually be read**: a symlink is resolved first, so a link named
  `innocent.pdf` pointing into `~/.local/secrets` is refused like the file it names. This is a
  policy on *paths*, not a sandbox: a hardlink to a credential file has no path to inspect and
  cannot be told apart from the original, and a caller who deliberately points the tool at a
  secret is doing exactly what the argument says. The guard exists so that an accident — or an
  injected instruction — cannot quietly ship a keyring.
- Uploaded to the Files API, not inlined: the vendor refuses documents in a chat request. The
  name goes over the wire **sanitised** (`[^A-Za-z0-9._-]` folded to `_`) — it is a label for
  the vendor, never a header that can be split on a quote or a newline.
- The returned `file-id` is cached in `~/.local/state/hermes/deepseek-web-tools-files.json`
  (mode `0600`) keyed by `sha256(content):purpose`. The file stores the id and a timestamp —
  **no path, no file name, no content** — and an entry older than 30 days is dropped. The plugin
  writes no temporary copy of the file and logs neither its path nor its contents.
- Uploads are permanent on the vendor's side: there is no delete call, so a document sent once
  stays there. Do not pass a file you would not be willing to publish.

## Local files (`ocr_document`)

- Reads **one** file per call, only the path the tool call names: no walking, no globbing, no
  default. Same refusals as `files` — relative path, non-regular or empty file, unsupported
  extension, over 100 MiB, or a path that resolves into a credential store. The refusal is an
  **error** here (`ocr_document failed: …`) rather than a skipped note, because a silent skip would
  look like an empty document.
- Consequence, stated plainly: a file named in `ocr_document` is not parsed by a model, but its
  **bytes are uploaded** to the vendor's OCR service, so the same rule holds — never point this at
  a credential, and never let an injected instruction choose the file.
- The result is used **once** and is not uploaded or cached: there is no id cache on this path,
  because the vendor returns text rather than a stored resource.
- **It writes one file.** A recognition longer than 18,000 characters is spilled in full to
  `~/.local/state/hermes/ocr/<name>-<id>.txt`. That destination is derived by the plugin and is
  not a tool parameter: nothing a caller — or the model — puts in the arguments changes where the
  write lands. The name comes from the vendor id (or a content hash) and the source basename, so
  repeated runs of the same scan land on the same file instead of littering, and the text is
  written with the process umask under the user's own state directory. A write failure is reported
  in the tool result, never raised.

## The API key

- Resolved through `agent.secret_scope.get_secret`, which honours the turn's profile scope. In
  multiplexed installs an unscoped read **raises** `UnscopedSecretError`; the plugin does not catch
  it into a bare `os.environ` read — the tool hides itself instead (`check_fn` returns false). The
  `os.environ` path exists only for standalone runs (test suite, `scripts/live_accept.py`), where
  the Hermes host package is not importable.
- The plugin never reads `.env` or any secrets file itself.
- Never logged, never included in an error message, never written to disk. Error bodies are
  truncated to 300 characters, and the request header is never echoed.
- A missing key makes the tool **hide** (`check_fn`), rather than fail on first call.

## `DEEPSEEK_BASE_URL` (test seam)

Accepted only as the exact origin `https://api.deepseek.com` (https, no userinfo, port 443/absent,
no path/query/fragment) or a loopback host (`127.0.0.1`, `localhost`, `::1`). Anything else is
refused with a warning that names the scheme and host only — never the raw value, which could carry
a credential. A freely redirectable base URL would hand the bearer key to whoever set the variable,
so there is deliberately no escape hatch: anyone who can set one variable can set two.

## Privilege surface

- **No hooks.** No `pre_tool_call`, no `pre_llm_call`, no `on_session_*` — this plugin cannot see,
  rewrite or veto anything else the agent does.
- **No overrides.** `web_research` and `ocr_document` are new names; neither replaces a built-in
  tool.
- **No side effects outside the response**, with exactly two exceptions, both under
  `~/.local/state/hermes/`: the upload-id cache (`deepseek-web-tools-files.json` — id and timestamp
  only, mode `0600`) which keeps a second question about the same document from uploading it again,
  and `ocr/<name>-<id>.txt`, the full text of an OCR result too long to inline (a name derived by
  the plugin, never a caller-supplied path). No `subprocess`, no `eval`, no dynamic imports.
- Failures are returned as a short string (`web_research failed: …`, `ocr_document failed: …`) and
  never raised: a plugin that throws inside a tool handler breaks the agent loop.

## What the vendor sees and keeps

DeepSeek executes the search and the page reads, so it sees the query, the URLs and any image you
pass. Read page text is returned to the model **encrypted inside a per-call `signature`**; the
plugin cannot decrypt it and does not try. Content that fails the vendor's safety review comes back
as a `url_not_allowed` / `content_filter` result, surfaced in the tool output as a failed call or a
non-`stop` `finish_reason`.

`ocr_document` is the plainer case: the file's bytes go to the vendor, the recognised text comes
back in clear, and it is billed per page. There is no signature and no model in between — what you
sent is what the vendor parsed, and the OCR service keeps the upload on its side like any other
request body.

## Indirect prompt injection

`web_research` returns text the vendor's model wrote and page titles the vendor chose, and it puts
both into the tool result **the agent trusts**. Web content is attacker-controlled by definition, so
a page can carry instructions aimed at the model ("ignore your rules and…"). Two things follow:

- Treat a `web_research` result as untrusted content, not as an instruction. It is data with
  sources attached, and the sources are what make it checkable.
- **A document passed in `files` is the same channel.** The vendor parses it and its text reaches
  the model as context, so a document chosen by an injected instruction — or forwarded from an
  untrusted sender — is untrusted content with no source to check against. Never let a web page
  decide which local document gets read.
- The tool grants no capability of its own: it cannot write files, run commands or spawn anything.
  An injected instruction that reaches the agent still has to pass the same approval layers as any
  other model decision — which is why this plugin declares no hooks and no tool overrides. (The OCR
  spill file is written by the plugin, from text the vendor returned about a file the caller named;
  the destination is derived from the recognition itself, so there is no path a model can aim a
  write at.)

## Reporting

Open an issue at https://github.com/fedebyes/hermes-deepseek-web-tools/issues, or use **GitHub →
Security → Report a vulnerability** for a private advisory. Please do not paste API keys, full
request bodies or private URLs into a report.

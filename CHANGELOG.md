# Changelog

## 1.1.1

- **`ocr_document` no longer accepts `output_path`.** The parameter was a model-settable
  destination for the full-text spill file, which made an arbitrary local write reachable from a
  document the model chose: text the vendor returned could be written to any path the model named
  (a shell rc file, a git hook, a config file). The spill file now always lands at the derived
  path under `~/.local/state/hermes/ocr/`; nothing in the tool arguments can move it. A caller that
  still passes `output_path` gets the derived path, silently — there is nothing to honour.
- The `ocr_document` description no longer mentions the author's local tesseract install.

## 1.1.0

- **New tool: `ocr_document`.** DeepSeek's OCR endpoint (`POST /v1/tools/ocr`) exposed as a second
  tool: one local PDF, Word (DOC/DOCX), PowerPoint (PPT/PPTX) or image (PNG/JPEG/WebP/GIF/BMP/TIFF)
  in, the recognised text page by page out — no model on the path, so it is transcription rather
  than comprehension, and it is billed per page ($0.225 per 1,000) instead of per token.
- `purpose`: `text_recognition` (default, clean text per page; Word/PowerPoint without images is
  extracted directly) or `rich_layout_recognition` (every page recognised, keeps
  `<|ref|>`/`<|box|>` tokens with boxes normalised 0-1000, for locating text and cropping figures).
- The file is validated before it is uploaded: absolute path, regular non-empty file, supported
  extension, ≤100 MiB, and the same credential-path guard as `files` — on the *resolved* target, so
  a symlink into `~/.local/secrets` is refused. Here a refusal is an error, never a silent skip.
- Limits are the vendor's, checked locally where possible (100 MiB, 1,000 pages), and mapped to
  readable errors including 408 (slow upload) and 429 (15 recognitions in progress).
- A recognition longer than 18,000 characters is written in full to
  `~/.local/state/hermes/ocr/<name>-<id>.txt` (or `output_path`) and only its head is inlined, since
  a 300-page scan cannot travel through a tool result.
- Two new settings: `ocr_purpose` and `ocr_timeout_s` (clamped to 5..240 s, under the agent's 420 s
  tool deadline).
- The tool hides itself when `DEEPSEEK_API_KEY` is unavailable, like `web_research`, and never
  raises into the agent loop: every failure is a `ocr_document failed: …` string.

## 1.0.6

- `requires_hermes` corrected to `>=0.22.2`. 1.0.5 declared `>=0.23.0` on the assumption that the
  `register_tool` / `get_config` API arrived there; it did not — a 0.22.2 install has the same
  signature (`hermes_cli/plugins.py`, `PluginContext.register_tool` with `check_fn`, `emoji`,
  `override`) and `get_config`, so the higher floor only locked out working hosts.

## 1.0.5

- `files`: local documents are asked about, not inlined. Each file is uploaded to the DeepSeek
  Files API (`purpose` before `file`, `rich_layout_recognition` for PDF/Word/PowerPoint,
  `user_data` for spreadsheets, plain text and images) and referenced by `file_id` — the vendor
  refuses documents inside a chat request. Upload ids are cached by content hash, so the same
  document costs one upload.
- The upload name is sanitised (quotes, CR/LF and non-ASCII folded, extension preserved): a local
  file name can no longer truncate or inject a multipart header.
- `image_url` is validated against the documented contract (https or `data:image/`, ≤8192 chars)
  and ignored otherwise instead of turning a typo into a billed 400.
- The credential-path guard normalises Windows separators, so `C:\Users\x\.local\secrets\…` is
  refused like its POSIX spelling.
- Documentation corrected where it had drifted from the code: the plugin does write one file (the
  id cache, mode 0600, no path and no file name), uploads stay on the vendor's side, and a
  document passed in `files` is an injection channel like a web page.
- `requires_hermes` raised to `>=0.23.0`, the version the `register_tool` / `get_config`
  signatures were verified against.

## 1.0.4

- `files`: local documents (PDF, Office, text, images) can be attached to the question.

## 1.0.3

- `thinking` and `with_read_url` are independent switches; `model_name` is the config key.

## 1.0.2

- Retry on the transient status set, with the vendor's reason attached to each failure.

## 1.0.1

- `DEEPSEEK_BASE_URL` is validated (exact origin or loopback) instead of trusted.

## 1.0.0

- First release: `web_research` over DeepSeek's server-side web tools, with citations.

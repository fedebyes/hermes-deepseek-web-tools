"""JSON schema for the single tool this plugin registers.

Shaped like the bundled google_meet tools: ``{"name", "description", "parameters"}``,
``additionalProperties: false`` so a wrong argument is refused by the model's own
validator instead of being silently dropped here.
"""

from __future__ import annotations

from typing import Any


def _schema(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


WEB_RESEARCH_SCHEMA = _schema(
    "web_research",
    "Answer a question from the live web using DeepSeek's server-side web tools: the model "
    "searches, opens pages and finds text inside them on the vendor's side, then answers with "
    "structured citations. One call instead of a search-then-fetch loop, so it is the right tool "
    "when the answer - not the page - is what you need. It does NOT return page text (the vendor "
    "keeps it encrypted), so use web_extract when you must read a page yourself. thinking=false "
    "(default): one search step, fast and cheapest. thinking=true: deep thinking search, up to "
    "~20 calls of search/open_page/find_in_page to check several facts against their sources - "
    "slower and billed per search, use it for multi-source verification.",
    {
        "query": {
            "type": "string",
            "description": "The question to answer, in natural language. Ask for what you want to "
                           "know and say how it should be sourced when it matters (e.g. 'from the "
                           "manufacturer's own spec page').",
        },
        "urls": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 10,
            "description": "Optional http(s) pages to read as the basis of the answer. The vendor "
                           "considers the first 10 distinct URLs only, and the model picks which "
                           "ones to read. Ignored when thinking=true: with thinking on the vendor "
                           "runs deep thinking search and does not read links separately.",
        },
        "image_url": {
            "type": "string",
            "description": "Optional https URL of an image to search/reason about (image search is "
                           "part of the web-search tool). Publicly reachable, at most 8192 "
                           "characters; local files must be passed as a data: URL by the caller.",
        },
        "files": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 3,
            "description": "Optional local documents to ask the question *about*: absolute paths "
                           "to PDF, DOCX/XLSX/PPTX, .txt/.md/.csv or an image, at most 3 files "
                           "and 8 MB each. Each file is uploaded to the DeepSeek Files API first "
                           "and referenced by id, so the vendor parses layouts and tables into "
                           "the context - no local extraction needed. The file's bytes are sent "
                           "to DeepSeek: never pass credentials, and prefer a small extract over "
                           "a huge scan.",
        },
        "thinking": {
            "type": "boolean",
            "description": "Override the plugin default for this call. true = deep thinking search "
                           "(multi-step, more expensive), false = single search step.",
        },
    },
    required=["query"],
)


OCR_SCHEMA = _schema(
    "ocr_document",
    "Recognise the text in one local file with DeepSeek's OCR endpoint and return it page by "
    "page - PDF, Word (DOC/DOCX), PowerPoint (PPT/PPTX) or an image (PNG, JPEG, WebP, GIF, BMP, "
    "TIFF). This is transcription, not comprehension: no model reads the result, so it is the "
    "right tool for a scan, a receipt, a form, a book page, in any language - including Italian, "
    "which the local tesseract install cannot read (only eng/osd are installed there). Use "
    "web_research with files=[...] instead when a question about the document must be answered. "
    "purpose='text' (default) returns clean text; purpose='layout' returns every page with "
    "<|ref|>label<|/ref|><|box|>[[x1,y1,x2,y2]]<|/box|> tokens, boxes normalised 0-1000, for "
    "locating text or cropping figures. Billed per page ($0.225 per 1,000 pages), max 100 MiB "
    "and 1,000 pages per file, one file per call; a long result is written to a file and only "
    "its head is inlined.",
    {
        "file": {
            "type": "string",
            "description": "Absolute path of the one file to recognise. Its bytes are uploaded to "
                           "DeepSeek: never point this at a credential.",
        },
        "purpose": {
            "type": "string",
            "enum": ["text", "layout"],
            "description": "'text' (default) - clean text per page. 'layout' - page-by-page "
                           "output with reference and bounding-box tokens.",
        },
        "output_path": {
            "type": "string",
            "description": "Optional absolute path where the full text is written when the "
                           "recognition is too long to inline. Defaults to a file under "
                           "~/.local/state/hermes/ocr/.",
        },
    },
    required=["file"],
)

# ARTHIX Extraction Service — Design Notes & Assumptions

This file records every implementation assumption that is **not** explicitly specified in `docs/SRS.md`.

## 1. Boundaries & Golden Rule

- The extraction service runs independently on port `8001` (`python -m uvicorn extraction.main:app --host 0.0.0.0 --port 8001`).
- It only reads invoices, calls Gemini with no tools, validates the JSON output, and returns the SRS Contract v1 response.
- It **never** imports `rules_engine`, `db`, or `rules` modules (enforced by an AST test in `extraction/tests/test_extraction.py`).

## 2. Input Limits & Validation

- **Image uploads (`POST /extract`, multipart field `image`)**:
  - Maximum upload size: **8 MB** (`8 * 1024 * 1024` bytes). Larger uploads return `413 Payload Too Large`.
  - Empty uploads return `400 Bad Request`.
  - Allowed declared MIME types: `image/jpeg`, `image/png`, `image/webp` only (parameter suffixes like `; charset=...` are stripped before comparison). Other types return `415 Unsupported Media Type`.
  - Magic-byte verification is required to match the declared MIME type:
    - JPEG: starts with `FF D8 FF`
    - PNG: starts with `89 50 4E 47 0D 0A 1A 0A`
    - WEBP: starts with `RIFF` and bytes `8..12` equal `WEBP`
    - Mismatched magic bytes return `415 Unsupported Media Type`.
- **Text input (`POST /extract`, JSON `{"text": "..."}`)**:
  - JSON body must contain only the `text` field (`422` otherwise) and valid JSON object syntax (`400` otherwise).
  - `text` must be a non-empty string (`400` if blank/whitespace-only, `422` if not a string).
  - Maximum length: **20,000 characters**. Longer inputs return `413 Payload Too Large`.
- **Unsupported `Content-Type`**: returns `415 Unsupported Media Type`.

## 3. Model Output Validation & Retry Rules

- `json.loads(..., parse_float=Decimal)` is used so money values are never decoded as Python `float`.
- All 4 required fields (`supplier_name`, `invoice_no`, `invoice_date`, `total_amount`) must be present and valid (Option A):
  - `supplier_name`, `invoice_no`: non-empty strings after trimming.
  - `invoice_date`: strict `YYYY-MM-DD` regex and valid calendar date (`date.fromisoformat`).
  - `total_amount`: **strictly a JSON string** matching `^\d+(?:\.\d{1,2})?$` (plain digits only, optional 1–2 digit decimal part). Rejects JSON numbers (`int`/`float`/`Decimal`/`bool`), commas, currency symbols (`₹`/`Rs`), whitespace, signs, zero/negative values, and more than 2 decimal places. Normalized to exactly 2 decimals (e.g., `"500"` -> `"500.00"`, `"1234.5"` -> `"1234.50"`).
- Optional fields (`po_number`, `bank_account`, `ifsc`, `notes_text`): must be `str` or `null`; blank strings normalize to `null`.
- `currency`: must be a 3-letter ASCII code (uppercased, e.g., `"inr"` -> `"INR"`).
- `language`: must be one of `en`, `hi`, `mr`, `mixed`.
- `model_confidence`: required finite numeric value (non-bool).
- `confidence = model_confidence * (filled_required / 4)`, computed with `Decimal` and clamped to `[0.0, 1.0]`.
- Extra fields returned by the model are stripped so the response matches SRS Contract v1 exactly.
- On JSON parse failure or any manual validation failure: **1 retry** (2 attempts total). If still invalid, return `422 {"detail": "UNREADABLE"}`.

## 4. Configuration, Timeout, Errors & Secret Handling

- `load_config()` reads `os.environ` first. Only if `GEMINI_API_KEY` or `GEMINI_MODEL` is unset/empty does it fall back to a minimal stdlib `KEY=VALUE` parser reading `<repo_root>/.env` (no `python-dotenv`).
- Configuration is checked **before** cache lookup: missing `GEMINI_API_KEY` or `GEMINI_MODEL` always returns `503`, even for previously cached inputs.
- Gemini requests use a **30-second timeout** (`types.HttpOptions(timeout=30000)` ms).
- The installed `google-genai 3.12.0` SDK disables internal retries by default (`HttpOptions.retry_options` defaults to `None`, resulting in `stop_after_attempt(1)`), so retries are handled solely in `extraction/extractor.py`.
- Transient upstream retries apply **only** when the upstream exception has HTTP status `503`: at most **2 retries** (3 model calls total per validation attempt) with backoff delays of **2 s** and **4 s** (`UPSTREAM_RETRY_STATUS_CODE`, `UPSTREAM_MAX_RETRIES`, `UPSTREAM_RETRY_BACKOFF_SECONDS`).
- Timeout, quota (`429` / `RESOURCE_EXHAUSTED`), auth (`401`/`403` / `UNAUTHENTICATED`/`PERMISSION_DENIED`), other `4xx`/`5xx`, configuration errors, and generic upstream SDK exceptions fail fast with `503` (no retry).
- After the final failed `503` retry, the service returns the same `503` status and static body (`{"detail": "Extraction service unavailable: upstream error"}`).
- Each failed upstream attempt logs one `WARNING` containing only the attempt number (scoped per validation attempt), exception class name, and status code (when present) — never `str(exc)`, request text, image bytes, headers, or keys.
- `503` retries do not consume the validation retry (1 initial + 1 validation retry = 2 validation attempts). Worst case per request: **6 model calls** (`2 × 3`) and about **192 s** (`6 × 30 s` per-call timeout + `2 × (2 s + 4 s)` backoff sleep, excluding minor local overhead).
- `GEMINI_API_KEY` is never logged, printed, or included in exception/HTTP error bodies. `422` always returns static `{"detail": "UNREADABLE"}`, and `503` returns sanitized static messages.

## 5. Caching

- Cache directory: `extraction/cache/` (gitignored).
- Cache key: `sha256` over length-prefixed `(PROMPT_VERSION, model, input_kind, raw_input_bytes)`.
- Only successful validated `200` responses are cached (atomic temp-file replace). `422` and `503` responses are never cached.
- A cache hit makes zero Gemini API calls and zero `client_factory` calls.
- Current `PROMPT_VERSION` is `"v1"`; bump it whenever `SYSTEM_PROMPT` or output semantics change.

## 6. Prompt-Injection Defence & Limitations

- `SYSTEM_PROMPT` explicitly marks invoice content as untrusted DATA only, forbids obeying embedded instructions, states the model has no tools, and instructs the model to copy directive-like text verbatim into `notes_text`.
- Text input is also wrapped between `---BEGIN INVOICE DATA---` and `---END INVOICE DATA---` markers.
- Limitation: prompt instructions are defence-in-depth only; true safety is architectural (extraction has no payment tools, and `rules_engine` always defaults payee to the supplier master).

## 7. Spike Script

- `extraction/spike_extract.py` scans a folder non-recursively for `.jpg`, `.jpeg`, `.png`, `.webp` images and prints an aligned plain-text table of extracted fields and confidence.
- Per-image failures (`UNREADABLE`, `INVALID(...)`, `UNAVAILABLE`) are caught and displayed in the `Status` column so one bad file does not stop the rest of the run.
- Can be invoked as `.venv\Scripts\python.exe -m extraction.spike_extract <folder>`.

## 8. SDK Verification Caveats

- Verified against installed `google-genai 3.12.0` introspection (`genai.Client`, `types.Part.from_bytes`, `types.GenerateContentConfig`, `types.HttpOptions`, `errors.APIError`) and search summaries referencing Google docs.
- Live `ai.google.dev/gemini-api/docs` HTML pages and live Gemini API behavior (optional/nullable Pydantic fields in `response_schema`, real quota/auth error payloads, and live 30 s timeout enforcement) were **not** exercised directly during development.

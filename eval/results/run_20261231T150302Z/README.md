# ARTHIX Evaluation Run (20261231T150302Z)

- **Mode:** `extract`
- **Dataset:** `data\synthetic\invoices.jsonl` (sha256: `7f7ac4f2e9e248226e513bb1f4a6e5a36212198a59a101f287691ad6acc69527`)
- **Cases run:** 100 (evaluated: 76, extraction_failed: 24)
- **Git commit:** `78ee42f` (dirty: `True`)
- **Weekly budget:** `INR 200000`
- **Extract endpoint:** `http://127.0.0.1:8001/extract`
- **Delay between /extract calls:** `4.5s`

## Reproduce

```powershell
.venv\Scripts\python.exe -m eval.run_eval --mode extract --delay 4.5
```

## Caveats

- **Extraction denominators:** `metrics.json` reports both `strict` (headline) and `evaluated_only` views. See `eval/NOTES.md` for exact denominator definitions.
- **`notes_text` excluded from headline:** benign remarks in `raw_text` can make `notes_text` differ from `gold_invoice.notes_text`.
- **Latency transports differ:** `/extract` latency is `HTTP, includes Gemini`; `/evaluate` latency is `in-process` (`TestClient`).
- **`/evaluate` latency is in-process (`TestClient`):** excludes TCP/HTTP network overhead.
- **Fresh temp DB:** every run uses an isolated temp SQLite database; `data/arthix.sqlite` is never touched.
- **Labels and engine untouched:** mismatches are reported honestly in `mismatches.md`.

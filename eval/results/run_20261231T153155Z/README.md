# ARTHIX Evaluation Run (20261231T153155Z)

- **Mode:** `extract`
- **Dataset:** `data\synthetic\invoices.jsonl` (sha256: `7f7ac4f2e9e248226e513bb1f4a6e5a36212198a59a101f287691ad6acc69527`)
- **Cases run:** 100 (evaluated: 100, extraction_failed: 0)
- **Git commit:** `46327f5` (dirty: `True`)
- **Weekly budget:** `INR 200000`
- **Extract endpoint:** `http://127.0.0.1:8001/extract`
- **Delay between /extract calls:** `5.0s`

## Reproduce

```powershell
.venv\Scripts\python.exe -m eval.run_eval --mode extract --delay 5.0 --timeout 200
```

## Caveats

- **Extraction denominators:** `metrics.json` reports both `strict` (headline) and `evaluated_only` views. See `eval/NOTES.md` for exact denominator definitions.
- **`notes_text` excluded from headline:** benign remarks in `raw_text` can make `notes_text` differ from `gold_invoice.notes_text`.
- **Latency transports differ:** `/extract` latency is `HTTP, includes Gemini`; `/evaluate` latency is `in-process` (`TestClient`).
- **`/evaluate` latency is in-process (`TestClient`):** excludes TCP/HTTP network overhead.
- **Fresh temp DB:** every run uses an isolated temp SQLite database; `data/arthix.sqlite` is never touched.
- **Labels and engine untouched:** mismatches are reported honestly in `mismatches.md`.

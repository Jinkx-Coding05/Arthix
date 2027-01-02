# ARTHIX Evaluation Run (20261230T162628Z)

- **Mode:** `rules`
- **Dataset:** `data\synthetic\invoices.jsonl` (sha256: `7f7ac4f2e9e248226e513bb1f4a6e5a36212198a59a101f287691ad6acc69527`)
- **Cases run:** 100 (evaluated: 100, extraction_failed: 0)
- **Git commit:** `f88f6ac` (dirty: `True`)
- **Weekly budget:** `INR 200000`
- **Extraction confidence (fixed):** `0.95`

## Reproduce

```powershell
.venv\Scripts\python.exe -m eval.run_eval
```

## Caveats

- **C9 caveat:** `rules` mode uses a fixed `extraction_confidence=0.95`. C9 (`LOW_CONFIDENCE`, threshold `< 0.75`) is **NOT exercised** by this run.
- **No LLM extraction tested:** `rules` mode sends `gold_invoice` directly to `/evaluate`.
- **`/evaluate` latency is in-process (`TestClient`):** excludes TCP/HTTP network overhead.
- **Fresh temp DB:** every run uses an isolated temp SQLite database; `data/arthix.sqlite` is never touched.
- **Labels and engine untouched:** mismatches are reported honestly in `mismatches.md`.

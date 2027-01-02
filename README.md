# ARTHIX: Autonomous Supplier Payment Assistant

ARTHIX is a Telegram bot for small shopkeepers. The owner sends an invoice photo, Gemini only extracts the data, and a deterministic rules engine (C1-C9) decides AUTO_PAY, HOLD or BLOCK. Held invoices need owner approval. Duplicate and weekly budget blocks cannot be overridden. Payments are mock (test mode).

## Architecture

```mermaid
flowchart LR
U[Owner on Telegram] <--> N[n8n]
N -->|photo| E[Extraction service :8001]
E -->|JSON| N
N -->|evaluate and approve| R[Rules engine :8000]
R -->|decision and reason| N
R <--> D[(SQLite)]
```

## Setup

1. `python -m venv .venv`
2. `.venv\Scripts\python.exe -m pip install -r requirements.txt`
3. Copy `.env.example` to `.env` and fill it. Set `ARTHIX_API_KEY` in the rules engine terminal.
4. `.venv\Scripts\python.exe -m uvicorn rules_engine.main:app --host 0.0.0.0 --port 8000`
5. `.venv\Scripts\python.exe -m uvicorn extraction.main:app --host 0.0.0.0 --port 8001`
6. Run n8n in Docker with a cloudflared tunnel, import `n8n/wf1.json`, add credentials, and put your bot token in the Send Hold URL.

## Tools

Python, FastAPI, SQLite, Gemini API, n8n, Docker, cloudflared.

## Testing and data

- Automated tests: 91 passed on main.
- Live tests: [QA log](docs/QA_LOG.md)
- Synthetic dataset: [details](data/README_DATA.md)
- Injection tests: [report](eval/INJECTION_REPORT.md)
- Limited simulated baseline: [method](eval/baseline/README.md)

## Limitations

Mock payments, synthetic data, photo input only in n8n, `/log` not verified live, regex injection scan is only an extra layer, small baseline, tunnel URL changes on restart, no voice, cloud or cash-flow features.

## Background

- [OWASP LLM01](https://genai.owasp.org/llm-top-10/)

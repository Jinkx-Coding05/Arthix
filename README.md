\# ARTHIX



A Telegram bot that helps small shopkeepers check supplier invoices before paying.

Send an invoice photo. Gemini only extracts the fields; a rules engine in code

decides AUTO\_PAY, HOLD or BLOCK. Payments are mock (test mode).



\*\*Demo video:\*\* TODO\_VIDEO\_LINK

\*\*Team Inner Spark:\*\* Anjali TODO\_SURNAME, TODO\_YOUR\_NAME



\## How it works

Telegram -> n8n -> extraction service (:8001) -> rules engine (:8000) -> mock payment



\- The LLM extracts, rules decide.

\- At evaluation time the payee is taken from the supplier master, not the invoice.

&#x20; An owner approving a held invoice can pay the invoice's bank account once.

\- The rules engine returns reasons in Hindi and English.



\## Setup (Windows, Python 3.12)

&#x20;   py -3.12 -m venv .venv

&#x20;   .\\.venv\\Scripts\\Activate.ps1

&#x20;   pip install -r requirements.txt

&#x20;   python -m pytest -q



Copy `.env.example` to `.env` and fill it. Never commit `.env`.



Run each service in its own window, from the repo root:



&#x20;   python -m uvicorn extraction.main:app --host 0.0.0.0 --port 8001

&#x20;   python -m uvicorn rules\_engine.main:app --host 0.0.0.0 --port 8000



The rules engine does not read `.env`: set `ARTHIX\_API\_KEY` and `WEEKLY\_BUDGET`

in its PowerShell window first.



\## n8n and Telegram

1\. Start Docker Desktop, then run the tunnel in its own window:



&#x20;      docker run --rm -it cloudflare/cloudflared:latest tunnel --url http://host.docker.internal:5678



2\. Start n8n, using your tunnel URL:



&#x20;      docker run -d --name n8n -p 5678:5678 -v n8n\_data:/home/node/.n8n -e GENERIC\_TIMEZONE=Asia/Kolkata -e N8N\_PROXY\_HOPS=1 -e WEBHOOK\_URL=https://YOUR-TUNNEL.trycloudflare.com/ docker.n8n.io/n8nio/n8n



3\. Open http://localhost:5678 and import `n8n/wf1.json`.

4\. Create credentials: Telegram API (bot token), and Header Auth with name

&#x20;  `X-API-Key` and value `ARTHIX\_API\_KEY` for the nodes calling port 8000.

5\. In the Send Hold node URL, replace `YOUR\_BOT\_TOKEN\_HERE` with your bot token.

&#x20;  Set your owner chat ID in the workflow. Do not commit either.

6\. Start both services, then publish the workflow.



If the tunnel URL changes, run `docker rm -f n8n`, repeat step 2 and publish again.

The `n8n\_data` volume keeps your workflows.



\## Results (synthetic data, not real-world accuracy)

| Test | Result |

|---|---|

| Decisions, 100 text invoices (evaluation script) | 98/100 |

| Bad cases not auto-paid | 40/42 |

| Normal invoices wrongly held | 0/58 |

| Required fields, 100 text invoices | 100/100 |

| Required fields, 48 rendered images | 47/48 |

| Phone photos of a screen (manual check) | 4/4 |

| Manual baseline | pending |



Live bot tests passed: AT-01, 02, 03, 04, 06, 07, 08, 11 (AT-11 with a lowered

budget). Not run: AT-05, 09, 10, 12 to 18.



\## Known limitations

\- The bot handles invoice photos only; text and file uploads get no reply.

\- Log export and the weekly report are not connected in n8n.

\- No friendly message if extraction fails or the engine is down.

\- Owner-only access has not been verified.

\- Extraction sometimes drops a zero from the bank account, so a correct invoice

&#x20; can be held.

\- Two injected invoices (Hindi and Marathi, Devanagari) were auto-paid to the real

&#x20; supplier in evaluation. The regex scan is only an extra layer.

\- The bot token must be entered by hand in the Send Hold node URL.

\- The tunnel URL changes on restart. Payments are mock and data is synthetic.

\- Printed bills were not tested.



Details: `eval/LIMITATIONS.md`, `eval/INJECTION\_REPORT.md`, `data/README\_DATA.md`


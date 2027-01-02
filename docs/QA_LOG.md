# ARTHIX Live QA Log (2 Jan 2027)

Live tests on Telegram + n8n, test-mode payments only.
Result: 8 of 18 PASS, 10 NOT RUN.

| Test | Case | Result |
|---|---|---|
| AT-01 | Normal invoice, auto pay | PASS |
| AT-02 | Same invoice again, block | PASS |
| AT-03 | Same invoice, new message, block | PASS |
| AT-04 | Amount outside PO tolerance, hold | PASS |
| AT-05 | Amount within tolerance, auto pay | NOT RUN |
| AT-06 | Bank account changed, hold | PASS |
| AT-07 | Owner approve, test payment | PASS |
| AT-08 | Owner reject, no payment | PASS |
| AT-09 | Unknown supplier | NOT RUN |
| AT-10 | PO not found | NOT RUN |
| AT-11 | Weekly budget exceeded, block (limit lowered for test) | PASS |
| AT-12 | Approve on duplicate stays blocked | NOT RUN |
| AT-13 | Injection in notes | NOT RUN |
| AT-14 | Unreadable photo | NOT RUN |
| AT-15 | Non-owner chat | NOT RUN |
| AT-16 | Rules engine down | NOT RUN |
| AT-17 | /log CSV download | NOT RUN |
| AT-18 | Hindi/Marathi invoice | NOT RUN |

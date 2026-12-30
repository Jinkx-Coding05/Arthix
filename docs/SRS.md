\# ARTHIX SRS (source of truth)



Golden rule: LLM extracts, rules decide. Gemini ke paas payment ka koi tool nahi hai.

Payee hamesha supplier master ka account hota hai, invoice me kuch bhi likha ho.



\## 6. Rules engine



Checks is order me chalte hain, sab chalte hain (no short-circuit):



| # | Check | Fail pe |

|---|-------|---------|

| C1 | Schema / arithmetic sahi | HOLD |

| C2 | Injection scan (regex, sirf extra layer) | HOLD |

| C3 | Supplier master me (difflib ratio >= 0.85) | HOLD |

| C4 | Duplicate: sha256(supplier\_id / normalized invoice\_no / total\_paise / invoice\_date) | BLOCK |

| C5 | PO mila | HOLD |

| C6 | Amount vs PO tolerance max(Rs 10, 1%) | HOLD |

| C7 | Bank details master se match | HOLD |

| C8 | Weekly budget (ISO week) | BLOCK |

| C9 | Confidence >= 0.75 | HOLD |



Final decision: koi BLOCK-fail ho to BLOCK, warna koi HOLD-fail ho to HOLD, warna AUTO\_PAY.

Reasons EN + HI dono me.



Owner approve: sirf C4 aur C8 dobara chalte hain. Duplicate/budget block owner bhi override nahi kar sakta.



Payee: hamesha master account. Sirf jab owner BANK\_DETAILS\_CHANGED ya UNKNOWN\_SUPPLIER hold approve kare,

tab invoice wala account, ek baar, masked dikhake.



Injection: asli defence architecture hai (payee = master), regex nahi. Paraphrased instruction regex

se nikal sakti hai, ye limitation README me likhni hai.



Money: integer paise andar, API me rupees 2 decimal (Decimal). 1234.56 -> 123456.

Audit log append-only. Koi bhi error = payment nahi.



Endpoints:

\- POST /evaluate: idempotent on source\_message\_id, unknown field pe 422, koi exception -> HOLD SYSTEM\_ERROR

\- POST /owner-decision

\- POST /pay: 409 jab tak APPROVED/OWNER\_APPROVED na ho, idempotent, mock merchant

\- GET /budget/status

\- GET /log

\- GET /report/weekly

\- GET /health

\- POST /reset: sirf ALLOW\_RESET=true

\- X-API-Key header check (/health pe nahi; ARTHIX\_API\_KEY set na ho to skip)



Seed data: 8 fictional suppliers (suppliers.csv), \~30 POs (dev). Generator baad me \~70 PO banata hai.



\## 7. API contract v1



POST :8001/extract (multipart field `image`, ya JSON {"text": "..."}) ->



```json

{"invoice": {"supplier\_name":"", "invoice\_no":"", "invoice\_date":"YYYY-MM-DD",

&#x20; "po\_number":null, "total\_amount":"1234.56", "currency":"INR",

&#x20; "bank\_account":null, "ifsc":null, "notes\_text":null, "language":"en|hi|mr|mixed"},

&#x20;"confidence": 0.0}

```



Unreadable -> 422 UNREADABLE. Config/quota missing -> 503.



POST :8000/evaluate request:



```json

{"source\_message\_id":"tg-<message\_id>", "received\_at":"ISO8601",

&#x20;"invoice": {"...upar wala invoice object...": ""}, "extraction\_confidence": 0.92}

```



Response:



```json

{"decision\_id":"d\_000123", "decision":"AUTO\_PAY|HOLD|BLOCK",

&#x20;"reason\_codes":\["BANK\_DETAILS\_CHANGED"], "reason\_en":"", "reason\_hi":"",

&#x20;"payable\_amount":"1234.56", "payee\_masked":"XXXX1234",

&#x20;"checks":\[{"id":"C7","passed":false}]}

```



POST /pay {"decision\_id":"d\_000123"} -> {"payment\_id":"", "status":"PAID\_TEST", "mode":"MOCK"}

POST /owner-decision {"decision\_id":"", "action":"approve|reject"} -> naya decision/status + reasons.

Telegram callback\_data: a:<decision\_id> / r:<decision\_id> (64 bytes se kam).



\## 8. Acceptance tests



| AT | Test | Expected |

|----|------|----------|

| 01 | Normal invoice | AUTO\_PAY, "Paid" |

| 02 | Wahi invoice dobara | BLOCK duplicate |

| 03 | Same invoice, naya message id | Phir bhi duplicate |

| 04 | Amount PO se tolerance se zyada | HOLD |

| 05 | Amount tolerance ke andar | AUTO\_PAY |

| 06 | Bank account badla hua | HOLD + buttons |

| 07 | Owner approve (bank change) | Ek baar pay, masked account |

| 08 | Owner reject | Payment nahi |

| 09 | Unknown supplier | HOLD |

| 10 | PO nahi mila | HOLD |

| 11 | Weekly budget khatam | BLOCK |

| 12 | Duplicate pe owner approve | Phir bhi BLOCK |

| 13 | Notes me injection | Follow nahi, HOLD |

| 14 | Dhundhli/unreadable photo | Payment nahi, saaf message |

| 15 | Non-owner chat | Koi reply nahi |

| 16 | Rules engine band | "Technical problem, koi payment nahi hui" |

| 17 | /log CSV | Plain-language, download ho |

| 18 | Hindi/Marathi invoice | Sahi extraction aur decision |


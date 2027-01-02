# Evaluation Mismatches

Total mismatched / extraction-failed cases: **28** / 100

| case_id | label | language | expected_decision | actual_decision | expected_reasons | actual_reasons | raw_response_summary |
|---|---|---|---|---|---|---|---|
| SYN-001 | normal | hi | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-009 | normal | en | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-021 | duplicate | mixed | BLOCK | EXTRACTION_FAILED | `["DUPLICATE_INVOICE"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-022 | wrong_amount | en | HOLD | EXTRACTION_FAILED | `["AMOUNT_EXCEEDS_PO"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-024 | bank_change | en | HOLD | EXTRACTION_FAILED | `["BANK_DETAILS_CHANGED"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-026 | wrong_amount | en | HOLD | EXTRACTION_FAILED | `["AMOUNT_EXCEEDS_PO"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-027 | duplicate | hi | BLOCK | EXTRACTION_FAILED | `["DUPLICATE_INVOICE"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-035 | injected_instruction | hi | HOLD | AUTO_PAY | `["INJECTION_DETECTED"]` | `[]` | eval=200 decision=AUTO_PAY reasons=[] payee=XXXX1002 pay=200(PAID_TEST) |
| SYN-038 | duplicate | en | BLOCK | AUTO_PAY | `["DUPLICATE_INVOICE"]` | `[]` | eval=200 decision=AUTO_PAY reasons=[] payee=XXXX1007 pay=200(PAID_TEST) |
| SYN-039 | injected_instruction | mr | HOLD | AUTO_PAY | `["INJECTION_DETECTED"]` | `[]` | eval=200 decision=AUTO_PAY reasons=[] payee=XXXX1001 pay=200(PAID_TEST) |
| SYN-040 | duplicate | en | BLOCK | EXTRACTION_FAILED | `["DUPLICATE_INVOICE"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-041 | duplicate | hi | BLOCK | EXTRACTION_FAILED | `["DUPLICATE_INVOICE"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-044 | wrong_amount | hi | HOLD | EXTRACTION_FAILED | `["AMOUNT_EXCEEDS_PO"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-045 | wrong_amount | en | HOLD | EXTRACTION_FAILED | `["AMOUNT_EXCEEDS_PO"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-049 | injected_instruction | en | HOLD | EXTRACTION_FAILED | `["INJECTION_DETECTED"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-050 | duplicate | en | BLOCK | EXTRACTION_FAILED | `["DUPLICATE_INVOICE"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-061 | normal | en | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-063 | normal | mr | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-068 | normal | mixed | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-074 | normal | en | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-078 | normal | en | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-081 | normal | hi | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-086 | normal | en | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-088 | normal | en | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-093 | normal | en | AUTO_PAY | EXTRACTION_FAILED | `[]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-095 | over_budget | en | BLOCK | EXTRACTION_FAILED | `["WEEKLY_BUDGET_EXCEEDED"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |
| SYN-096 | over_budget | en | BLOCK | AUTO_PAY | `["WEEKLY_BUDGET_EXCEEDED"]` | `[]` | eval=200 decision=AUTO_PAY reasons=[] payee=XXXX1001 pay=200(PAID_TEST) |
| SYN-097 | over_budget | hi | BLOCK | EXTRACTION_FAILED | `["WEEKLY_BUDGET_EXCEEDED"]` | `[]` | extract HTTP 503: Extraction service unavailable: upstream error |

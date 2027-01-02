# ARTHIX Synthetic Invoice Images

## Contents

- **48 JPEG images** (24 cases × 2 variants: `clean` and `photo`),
  rendered from `raw_text` only in `data/synthetic/invoices.jsonl` via headless Microsoft Edge
  with Windows' `Nirmala UI` font.
- **`manifest.json`** — maps each image filename to `case_id`, `language`, and `variant`.

## Selection

- Fixed seed `20270102` used to sample 6 cases per language (`en`, `hi`, `mr`, `mixed`),
  with all 6 `injected_instruction` cases force-included.

## Limitations & Intended Use

- **Synthetic invoices:** All suppliers, purchase orders, bank accounts, IFSC codes, and invoice
  texts are fictional demo data.
- **Simulated `photo` variant:** The `photo` variant is simulated with Pillow (slight rotation,
  uneven lighting gradient, mild brightness/contrast shift, slight Gaussian blur, mild grain, and
  JPEG compression). It is **not** a real phone camera photograph.
- **Extraction accuracy only, not decisions:** This image set is intended solely for testing
  extraction accuracy (OCR/VLM reading of fields). It must **not** be used to evaluate approval
  decisions, because duplicate (`C4`) and weekly budget (`C8`) checks depend on earlier invoices
  that are not included in this 24-case sample.

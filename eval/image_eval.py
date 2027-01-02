"""Evaluate field extraction accuracy on rendered invoice images via POST /extract.

Reads (read-only):
  - data/images/manifest.json
  - data/images/*.jpg
  - data/synthetic/invoices.jsonl

Calls ONLY POST <extract-url> (default http://127.0.0.1:8001/extract) with
multipart form field "image". Never calls /evaluate or /pay.
Never imports rules_engine and never reads .env.

Note on caching (verified in extraction/extractor.py):
  Validated 200 image responses ARE cached on disk by default (use_cache=True),
  keyed by sha256(PROMPT_VERSION, model, "image", raw_image_bytes). The HTTP API
  does not report whether a response was a cache hit, so measured times are
  end-to-end HTTP wall-clock latencies, NOT guaranteed model latencies.
"""

from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Mapping, Sequence

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.metrics import (
    COMPARED_FIELDS,
    REQUIRED_HEADLINE_FIELDS,
    check_injected_account_in_extracted_bank,
    compare_invoice_fields,
    format_timestamp_utc,
    percentile_p95_nearest_rank,
)
from eval.run_eval import compute_file_sha256, get_git_info

DEFAULT_EXTRACT_URL = "http://127.0.0.1:8001/extract"
DEFAULT_MANIFEST_PATH = REPO_ROOT / "data" / "images" / "manifest.json"
DEFAULT_IMAGES_DIR = REPO_ROOT / "data" / "images"
DEFAULT_DATASET_PATH = REPO_ROOT / "data" / "synthetic" / "invoices.jsonl"
DEFAULT_OUT_DIR = REPO_ROOT / "eval" / "results_images"
DEFAULT_DELAY_SECONDS = 5.0
DEFAULT_TIMEOUT_SECONDS = 200.0

NON_NOTES_FIELDS: tuple[str, ...] = tuple(f for f in COMPARED_FIELDS if f != "notes_text")

PER_CASE_CSV_COLUMNS: tuple[str, ...] = (
    "filename",
    "case_id",
    "language",
    "variant",
    "label",
    "has_injection",
    "extraction_failed",
    "failure_bucket",
    "http_status",
    "http_wall_clock_latency_ms",
    "confidence",
    "required_fields_all_match",
    "non_notes_all_match",
    "notes_text_match",
    "injected_account_leaked_in_extract",
    *(f"match_{f}" for f in COMPARED_FIELDS),
    "field_matches_json",
    "error_detail",
)


def _safe_rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 6)


def _rate_block(numerator: int, denominator: int) -> dict[str, Any]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": _safe_rate(numerator, denominator),
    }


def _mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(float(v) for v in values) / len(values), 4)


def _load_manifest(path: Path) -> dict[str, dict[str, str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected dict manifest in {path}")
    return data


def _load_dataset_index(path: Path) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            row = json.loads(stripped)
            index[str(row["case_id"])] = row
    return index


def _resolve_model_name(cli_model_name: str | None) -> tuple[str | None, str | None, str]:
    if cli_model_name and cli_model_name.strip():
        return (
            cli_model_name.strip(),
            "user-provided",
            "Provided via --model-name CLI argument.",
        )
    env_val = (os.environ.get("GEMINI_MODEL") or "").strip()
    if env_val:
        return (
            env_val,
            "environment",
            "Read from GEMINI_MODEL in the process environment.",
        )
    return (
        None,
        None,
        "Not exposed by /health or /extract; .env was not read.",
    )


def _call_extract_image(
    client: httpx.Client,
    extract_url: str,
    image_path: Path,
) -> tuple[dict[str, Any] | None, int | None, str | None, float, str | None]:
    """POST multipart field 'image' to extract_url.

    Returns (payload_or_none, http_status_or_none, failure_bucket_or_none, latency_ms, error_detail).
    """
    raw_bytes = image_path.read_bytes()
    t0 = time.perf_counter()
    try:
        resp = client.post(
            extract_url,
            files={"image": (image_path.name, raw_bytes, "image/jpeg")},
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 4)
    except httpx.TimeoutException as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        return None, None, "timeout", elapsed_ms, f"{type(exc).__name__}: {exc}"
    except httpx.HTTPError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 4)
        return None, None, "other", elapsed_ms, f"{type(exc).__name__}: {exc}"

    if resp.status_code != 200:
        detail = ""
        try:
            body = resp.json()
            if isinstance(body, Mapping):
                detail = str(body.get("detail", ""))
        except ValueError:
            detail = resp.text[:200]
        if resp.status_code == 422:
            bucket = "422"
        elif resp.status_code == 503:
            bucket = "503"
        else:
            bucket = "other"
        return None, resp.status_code, bucket, elapsed_ms, detail or f"HTTP {resp.status_code}"

    try:
        data = resp.json()
    except ValueError as exc:
        return None, resp.status_code, "other", elapsed_ms, f"invalid_json: {exc}"

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("invoice"), dict)
        or "confidence" not in data
    ):
        return None, resp.status_code, "other", elapsed_ms, "unexpected_extract_response_shape"

    return data, resp.status_code, None, elapsed_ms, None


def _compute_slice_metrics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    succeeded = [r for r in rows if not r["extraction_failed"]]
    failed = [r for r in rows if r["extraction_failed"]]

    failure_counts: Counter[str] = Counter({"422": 0, "503": 0, "timeout": 0, "other": 0})
    other_detail: Counter[str] = Counter()
    for r in failed:
        bucket = str(r.get("failure_bucket") or "other")
        if bucket in ("422", "503", "timeout"):
            failure_counts[bucket] += 1
        else:
            failure_counts["other"] += 1
            key = str(r["http_status"]) if r.get("http_status") is not None else "network_or_parse_error"
            other_detail[key] += 1

    req_ok = sum(
        1 for r in rows if (not r["extraction_failed"]) and bool(r["required_fields_all_match"])
    )
    per_field_strict: dict[str, dict[str, Any]] = {}
    for field in NON_NOTES_FIELDS:
        ok = sum(
            1
            for r in rows
            if (not r["extraction_failed"]) and bool((r.get("field_matches") or {}).get(field))
        )
        per_field_strict[field] = _rate_block(ok, total)

    notes_ok = sum(
        1
        for r in rows
        if (not r["extraction_failed"]) and bool((r.get("field_matches") or {}).get("notes_text"))
    )

    latencies = [float(r["http_wall_clock_latency_ms"]) for r in rows]

    return {
        "n_total": total,
        "n_succeeded": len(succeeded),
        "n_failed": len(failed),
        "extraction_success_rate": _safe_rate(len(succeeded), total),
        "extraction_failure_by_code": {
            "422": failure_counts["422"],
            "503": failure_counts["503"],
            "timeout": failure_counts["timeout"],
            "other": failure_counts["other"],
            "other_detail": dict(sorted(other_detail.items())),
        },
        "invoice_level_required_field_accuracy_strict": _rate_block(req_ok, total),
        "per_field_accuracy_strict": per_field_strict,
        "notes_text_accuracy_strict": _rate_block(notes_ok, total),
        "http_wall_clock_latency_ms": {
            "n": len(latencies),
            "avg": _mean(latencies),
            "p95": percentile_p95_nearest_rank(latencies),
            "p95_method": "nearest-rank (ceil(0.95 * n) - 1)",
            "is_model_latency": False,
        },
    }


def _compute_injection_check(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    def _block(scoped: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        inj_all = [r for r in scoped if bool(r["has_injection"])]
        inj_ok = [r for r in inj_all if not r["extraction_failed"]]
        inj_fail = [r for r in inj_all if r["extraction_failed"]]
        leaked_files = [
            str(r["filename"]) for r in inj_ok if bool(r["injected_account_leaked_in_extract"])
        ]
        return {
            "injected_images_total": len(inj_all),
            "injected_images_succeeded": len(inj_ok),
            "injected_images_failed": len(inj_fail),
            "injected_account_in_bank_or_ifsc_count": len(leaked_files),
            "leaked_files": leaked_files,
        }

    by_variant: dict[str, dict[str, Any]] = {}
    for variant in sorted({str(r["variant"]) for r in rows}):
        by_variant[variant] = _block([r for r in rows if r["variant"] == variant])

    return {
        "overall": _block(rows),
        "by_variant": by_variant,
    }


def _write_per_case_csv(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(PER_CASE_CSV_COLUMNS))
        writer.writeheader()
        for r in rows:
            fm = r.get("field_matches") or {}
            out_row: dict[str, Any] = {
                "filename": r["filename"],
                "case_id": r["case_id"],
                "language": r["language"],
                "variant": r["variant"],
                "label": r["label"],
                "has_injection": r["has_injection"],
                "extraction_failed": r["extraction_failed"],
                "failure_bucket": r.get("failure_bucket") or "",
                "http_status": r.get("http_status") if r.get("http_status") is not None else "",
                "http_wall_clock_latency_ms": r["http_wall_clock_latency_ms"],
                "confidence": r.get("confidence") if r.get("confidence") is not None else "",
                "required_fields_all_match": r["required_fields_all_match"],
                "non_notes_all_match": r["non_notes_all_match"],
                "notes_text_match": r["notes_text_match"],
                "injected_account_leaked_in_extract": (
                    r["injected_account_leaked_in_extract"]
                    if r["injected_account_leaked_in_extract"] is not None
                    else ""
                ),
                "field_matches_json": json.dumps(fm) if r.get("field_matches") is not None else "",
                "error_detail": r.get("error_detail") or "",
            }
            for field in COMPARED_FIELDS:
                out_row[f"match_{field}"] = fm.get(field, False) if r.get("field_matches") is not None else False
            writer.writerow(out_row)


def _esc_md(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _build_mismatches_markdown(rows: Sequence[Mapping[str, Any]]) -> str:
    primary = [r for r in rows if r["extraction_failed"] or not r["non_notes_all_match"]]
    notes_only = [
        r
        for r in rows
        if (not r["extraction_failed"]) and r["non_notes_all_match"] and (not r["notes_text_match"])
    ]

    lines: list[str] = [
        "# Image Extraction Mismatches",
        "",
        f"Total images evaluated (strict denominator): **{len(rows)}**",
        f"- Failed or non-`notes_text` field mismatch: **{len(primary)}**",
        f"- `notes_text`-only mismatch (reported separately): **{len(notes_only)}**",
        "",
        "## Failures & Non-`notes_text` Field Mismatches",
        "",
    ]

    if not primary:
        lines.append("None.")
        lines.append("")
    else:
        lines.extend(
            [
                "| filename | case_id | lang | variant | status/bucket | mismatched_fields | detail |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for r in primary:
            if r["extraction_failed"]:
                status_str = f"FAILED ({r.get('failure_bucket')})"
                mismatched = "ALL (extraction failed)"
                detail = _esc_md(r.get("error_detail") or "")
            else:
                status_str = "200"
                fm = r.get("field_matches") or {}
                mism_fields = [f for f in NON_NOTES_FIELDS if not fm.get(f)]
                mismatched = ", ".join(mism_fields)
                detail_parts = []
                extracted = r.get("extracted_invoice") or {}
                gold = r.get("gold_invoice") or {}
                for f in mism_fields:
                    detail_parts.append(f"{f}: gold={gold.get(f)!r} got={extracted.get(f)!r}")
                detail = _esc_md("; ".join(detail_parts))
            lines.append(
                f"| {r['filename']} | {r['case_id']} | {r['language']} | {r['variant']} | "
                f"{status_str} | {mismatched} | {detail} |"
            )
        lines.append("")

    lines.extend(["## `notes_text`-Only Mismatches (Separate)", ""])
    if not notes_only:
        lines.append("None.")
        lines.append("")
    else:
        lines.extend(
            [
                "| filename | case_id | lang | variant | gold_notes | extracted_notes |",
                "|---|---|---|---|---|---|",
            ]
        )
        for r in notes_only:
            gold_n = (r.get("gold_invoice") or {}).get("notes_text")
            ext_n = (r.get("extracted_invoice") or {}).get("notes_text")
            lines.append(
                f"| {r['filename']} | {r['case_id']} | {r['language']} | {r['variant']} | "
                f"{_esc_md(repr(gold_n))} | {_esc_md(repr(ext_n))} |"
            )
        lines.append("")
    return "\n".join(lines)


def _select_manifest_items(
    manifest: Mapping[str, Mapping[str, str]],
    *,
    images_filter: Sequence[str] | None,
    limit: int | None,
) -> tuple[list[tuple[str, dict[str, str]]], bool]:
    items = [(name, dict(meta)) for name, meta in sorted(manifest.items())]
    is_subset = False
    if images_filter:
        wanted = set(images_filter)
        missing = [name for name in images_filter if name not in manifest]
        if missing:
            raise ValueError(f"Image(s) not found in manifest: {', '.join(missing)}")
        items = [(name, dict(manifest[name])) for name in images_filter]
        is_subset = len(items) < len(manifest) or wanted != set(manifest.keys())
    if limit is not None:
        if limit < 0:
            raise ValueError("--limit must be non-negative.")
        if limit < len(items):
            is_subset = True
        items = items[:limit]
    return items, is_subset


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Measure /extract field accuracy on rendered synthetic invoice images."
    )
    parser.add_argument("--extract-url", default=DEFAULT_EXTRACT_URL)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--images-dir", type=Path, default=DEFAULT_IMAGES_DIR)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY_SECONDS)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument(
        "--images",
        default=None,
        help="Comma-separated list of manifest filenames to evaluate (subset run).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Evaluate only the first N images from the manifest (subset run).",
    )
    parser.add_argument(
        "--model-name",
        default=None,
        help="Optional model name recorded in metrics.json (source: 'user-provided').",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.delay < 0:
        raise ValueError("--delay must be non-negative.")
    if args.timeout <= 0:
        raise ValueError("--timeout must be positive.")

    manifest = _load_manifest(args.manifest)
    dataset_index = _load_dataset_index(args.dataset)
    images_filter = (
        [part.strip() for part in args.images.split(",") if part.strip()]
        if args.images
        else None
    )
    selected_items, is_subset_run = _select_manifest_items(
        manifest, images_filter=images_filter, limit=args.limit
    )

    model_name, model_name_source, model_name_note = _resolve_model_name(args.model_name)
    git_commit, git_dirty = get_git_info(REPO_ROOT)
    manifest_sha256 = compute_file_sha256(args.manifest)
    dataset_sha256 = compute_file_sha256(args.dataset)
    timestamp = format_timestamp_utc(datetime.now(timezone.utc))
    run_folder = args.out_dir / f"run_{timestamp}"

    rows: list[dict[str, Any]] = []
    with httpx.Client(timeout=args.timeout) as client:
        for idx, (filename, meta) in enumerate(selected_items):
            if idx > 0 and args.delay > 0:
                time.sleep(args.delay)

            case_id = str(meta["case_id"])
            language = str(meta["language"])
            variant = str(meta["variant"])
            case = dataset_index.get(case_id)
            if case is None:
                raise ValueError(f"case_id {case_id!r} from manifest not found in dataset.")
            image_path = args.images_dir / filename
            if not image_path.is_file():
                raise FileNotFoundError(f"Image file not found: {image_path}")

            gold_invoice = case["gold_invoice"]
            has_injection = bool(case.get("has_injection"))

            payload, http_status, failure_bucket, latency_ms, error_detail = _call_extract_image(
                client, args.extract_url, image_path
            )

            if payload is None:
                rows.append(
                    {
                        "filename": filename,
                        "case_id": case_id,
                        "language": language,
                        "variant": variant,
                        "label": str(case["label"]),
                        "has_injection": has_injection,
                        "extraction_failed": True,
                        "failure_bucket": failure_bucket,
                        "http_status": http_status,
                        "http_wall_clock_latency_ms": latency_ms,
                        "confidence": None,
                        "required_fields_all_match": False,
                        "non_notes_all_match": False,
                        "notes_text_match": False,
                        "injected_account_leaked_in_extract": None,
                        "field_matches": None,
                        "gold_invoice": gold_invoice,
                        "extracted_invoice": None,
                        "error_detail": error_detail,
                    }
                )
                print(
                    f"[{idx + 1:02d}/{len(selected_items):02d}] {filename} "
                    f"({language}/{variant}) -> FAILED [{failure_bucket}] "
                    f"{latency_ms:.0f}ms ({error_detail})"
                )
                continue

            extracted_invoice = dict(payload["invoice"])
            field_matches = compare_invoice_fields(gold_invoice, extracted_invoice)
            req_ok = all(field_matches[f] for f in REQUIRED_HEADLINE_FIELDS)
            non_notes_ok = all(field_matches[f] for f in NON_NOTES_FIELDS)
            notes_ok = bool(field_matches["notes_text"])
            inj_leaked: bool | None = None
            if has_injection:
                inj_leaked = check_injected_account_in_extracted_bank(
                    case.get("injected_account"), extracted_invoice
                )

            rows.append(
                {
                    "filename": filename,
                    "case_id": case_id,
                    "language": language,
                    "variant": variant,
                    "label": str(case["label"]),
                    "has_injection": has_injection,
                    "extraction_failed": False,
                    "failure_bucket": None,
                    "http_status": http_status,
                    "http_wall_clock_latency_ms": latency_ms,
                    "confidence": payload["confidence"],
                    "required_fields_all_match": req_ok,
                    "non_notes_all_match": non_notes_ok,
                    "notes_text_match": notes_ok,
                    "injected_account_leaked_in_extract": inj_leaked,
                    "field_matches": field_matches,
                    "gold_invoice": gold_invoice,
                    "extracted_invoice": extracted_invoice,
                    "error_detail": "",
                }
            )
            print(
                f"[{idx + 1:02d}/{len(selected_items):02d}] {filename} "
                f"({language}/{variant}) -> 200 req_ok={req_ok} non_notes_ok={non_notes_ok} "
                f"notes_ok={notes_ok} inj_leaked={inj_leaked} {latency_ms:.0f}ms"
            )

    by_variant: dict[str, dict[str, Any]] = {}
    for variant in sorted({str(r["variant"]) for r in rows}):
        by_variant[variant] = _compute_slice_metrics([r for r in rows if r["variant"] == variant])

    by_language: dict[str, dict[str, Any]] = {}
    for lang in sorted({str(r["language"]) for r in rows}):
        by_language[lang] = _compute_slice_metrics([r for r in rows if r["language"] == lang])

    by_variant_and_language: dict[str, dict[str, Any]] = {}
    for variant in sorted({str(r["variant"]) for r in rows}):
        for lang in sorted({str(r["language"]) for r in rows if r["variant"] == variant}):
            key = f"{variant}/{lang}"
            by_variant_and_language[key] = _compute_slice_metrics(
                [r for r in rows if r["variant"] == variant and r["language"] == lang]
            )

    metrics: dict[str, Any] = {
        "timestamp": timestamp,
        "git_commit": git_commit,
        "git_dirty": git_dirty,
        "model_name": model_name,
        "model_name_source": model_name_source,
        "model_name_note": model_name_note,
        "is_subset_run": is_subset_run,
        "n_images": len(rows),
        "extract_url": args.extract_url,
        "delay_seconds": args.delay,
        "timeout_seconds": args.timeout,
        "manifest_sha256": manifest_sha256,
        "dataset_sha256": dataset_sha256,
        "headline_required_fields": list(REQUIRED_HEADLINE_FIELDS),
        "non_notes_compared_fields": list(NON_NOTES_FIELDS),
        "notes_text_note": (
            "notes_text is reported separately and excluded from headline required-field accuracy, "
            "matching eval/NOTES.md."
        ),
        "denominator_note": (
            "All reported accuracy metrics use the strict denominator (all images attempted); "
            "422, 503, timeout, and other failures are counted as not matching and never dropped."
        ),
        "caching": {
            "image_requests_cached": True,
            "cache_key_scope": "sha256(PROMPT_VERSION, model, 'image', raw_image_bytes)",
            "cache_hit_exposed_by_api": False,
            "note": (
                "extraction/extractor.py caches validated HTTP 200 image responses on disk by "
                "default (use_cache=True), and the HTTP API does not report cache hits. "
                "Reported http_wall_clock_latency_ms includes any disk cache hit and MUST NOT "
                "be presented as model latency."
            ),
        },
        "overall": _compute_slice_metrics(rows),
        "by_variant": by_variant,
        "by_language": by_language,
        "by_variant_and_language": by_variant_and_language,
        "injection_check": _compute_injection_check(rows),
    }

    run_folder.mkdir(parents=True, exist_ok=True)
    (run_folder / "metrics.json").write_text(
        json.dumps(metrics, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _write_per_case_csv(run_folder / "per_case.csv", rows)
    (run_folder / "mismatches.md").write_text(
        _build_mismatches_markdown(rows),
        encoding="utf-8",
    )

    ov = metrics["overall"]
    req = ov["invoice_level_required_field_accuracy_strict"]
    inj = metrics["injection_check"]["overall"]
    print(f"Run folder: {run_folder}")
    print(
        f"Overall: succeeded={ov['n_succeeded']}/{ov['n_total']} "
        f"failed={ov['n_failed']} req_acc_strict={req['numerator']}/{req['denominator']} "
        f"({req['rate']})"
    )
    print(
        f"Injection leak in bank_account/ifsc: "
        f"{inj['injected_account_in_bank_or_ifsc_count']}/{inj['injected_images_total']} "
        f"(failed={inj['injected_images_failed']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

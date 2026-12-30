"""CLI spike script: extract invoices from a folder of images and print a table."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .extractor import (
    CACHE_DIR,
    ExtractionConfig,
    ExtractionConfigError,
    ExtractionUpstreamError,
    InvalidInputError,
    UnreadableInvoiceError,
    extract_invoice,
)

_EXT_TO_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

_COLUMNS = (
    ("file", "File"),
    ("supplier_name", "Supplier"),
    ("invoice_no", "Invoice No"),
    ("invoice_date", "Date"),
    ("po_number", "PO"),
    ("total_amount", "Total"),
    ("language", "Lang"),
    ("confidence", "Conf"),
    ("status", "Status"),
)


def collect_images(folder: Path) -> list[Path]:
    """Return sorted JPEG/PNG/WEBP image files directly inside folder."""
    if not folder.is_dir():
        raise NotADirectoryError(f"Not a directory: {folder}")
    return sorted(
        path
        for path in folder.iterdir()
        if path.is_file() and path.suffix.lower() in _EXT_TO_MIME
    )


def format_table(rows: list[dict[str, Any]]) -> str:
    """Format extraction rows as a plain-text aligned table."""
    if not rows:
        return "No images found."
    widths: dict[str, int] = {}
    for key, header in _COLUMNS:
        widths[key] = max(len(header), *(len(str(row.get(key, "") or "")) for row in rows))

    header_line = " | ".join(header.ljust(widths[key]) for key, header in _COLUMNS)
    sep_line = "-+-".join("-" * widths[key] for key, _ in _COLUMNS)
    data_lines = [
        " | ".join(str(row.get(key, "") if row.get(key) is not None else "-").ljust(widths[key]) for key, _ in _COLUMNS)
        for row in rows
    ]
    return "\n".join([header_line, sep_line, *data_lines])


def run_spike(
    folder: Path,
    *,
    client: Any | None = None,
    config: ExtractionConfig | None = None,
    cache_dir: Path = CACHE_DIR,
) -> str:
    """Extract every supported image in folder and return the formatted table."""
    rows: list[dict[str, Any]] = []
    for img_path in collect_images(folder):
        mime_type = _EXT_TO_MIME[img_path.suffix.lower()]
        row: dict[str, Any] = {
            "file": img_path.name,
            "supplier_name": "-",
            "invoice_no": "-",
            "invoice_date": "-",
            "po_number": "-",
            "total_amount": "-",
            "language": "-",
            "confidence": "-",
            "status": "OK",
        }
        try:
            data = img_path.read_bytes()
            result = extract_invoice(
                image_bytes=data,
                mime_type=mime_type,
                client=client,
                config=config,
                cache_dir=cache_dir,
            )
            invoice = result["invoice"]
            row.update(
                {
                    "supplier_name": invoice["supplier_name"],
                    "invoice_no": invoice["invoice_no"],
                    "invoice_date": invoice["invoice_date"],
                    "po_number": invoice["po_number"] or "-",
                    "total_amount": invoice["total_amount"],
                    "language": invoice["language"],
                    "confidence": f"{result['confidence']:.2f}",
                    "status": "OK",
                }
            )
        except UnreadableInvoiceError:
            row["status"] = "UNREADABLE"
        except InvalidInputError as exc:
            row["status"] = f"INVALID({exc.status_code})"
        except (ExtractionConfigError, ExtractionUpstreamError):
            row["status"] = "UNAVAILABLE"
        rows.append(row)

    return format_table(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run ARTHIX extraction on a folder of invoice images."
    )
    parser.add_argument("folder", type=Path, help="Folder containing JPEG/PNG/WEBP images.")
    args = parser.parse_args(argv)
    print(run_spike(args.folder))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

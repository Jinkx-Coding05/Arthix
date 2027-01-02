"""Render synthetic invoices as clean and photo-like JPEGs for extraction testing.

Uses headless Microsoft Edge to render raw_text with Windows' Nirmala UI font
(preserving Devanagari conjuncts and matras, since Pillow lacks raqm here).
Uses Pillow only for cropping, padding, mild simulated photo effects, and JPEG encoding.

Reads (read-only):
  - data/synthetic/invoices.jsonl

Writes:
  - data/images/<case_id>_clean.jpg
  - data/images/<case_id>_photo.jpg
  - data/images/manifest.json
  - data/images/README.md

Never imports rules_engine, never reads .env, never writes to data/synthetic/.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import html
import json
from pathlib import Path
import random
import subprocess
import tempfile
from typing import Any, Mapping, Sequence

from PIL import Image, ImageChops, ImageEnhance, ImageFilter, ImageOps

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATASET_PATH = REPO_ROOT / "data" / "synthetic" / "invoices.jsonl"
DEFAULT_OUT_DIR = REPO_ROOT / "data" / "images"
DEFAULT_EDGE_PATH = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")

DEFAULT_SEED = 20270102
PER_LANGUAGE_COUNT = 6
TARGET_LANGUAGES = ("en", "hi", "mr", "mixed")
FORCE_INCLUDE_LABEL = "injected_instruction"

VIEWPORT_WIDTH = 1400
VIEWPORT_HEIGHT = 1400
MIN_SCREENSHOT_MARGIN_PX = 40
CLEAN_PAD_PX = 64
MAX_JPEG_BYTES = 8 * 1024 * 1024  # 8 MB
NON_WHITE_THRESHOLD = 250


def load_dataset(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            rows.append(json.loads(stripped))
    rows.sort(key=lambda r: int(r["sequence"]))
    return rows


def select_cases(
    all_cases: Sequence[Mapping[str, Any]],
    *,
    per_language: int = PER_LANGUAGE_COUNT,
    seed: int = DEFAULT_SEED,
) -> list[dict[str, Any]]:
    """Pick per_language cases for each of en/hi/mr/mixed, force-including all injected_instruction."""
    forced_by_lang: dict[str, list[dict[str, Any]]] = defaultdict(list)
    pool_by_lang: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for case in all_cases:
        lang = str(case["language"])
        if lang not in TARGET_LANGUAGES:
            continue
        if str(case["label"]) == FORCE_INCLUDE_LABEL:
            forced_by_lang[lang].append(dict(case))
        else:
            pool_by_lang[lang].append(dict(case))

    rng = random.Random(seed)
    selected: list[dict[str, Any]] = []
    for lang in TARGET_LANGUAGES:
        forced = forced_by_lang[lang]
        if len(forced) > per_language:
            raise ValueError(
                f"Language {lang!r} has {len(forced)} {FORCE_INCLUDE_LABEL} cases, "
                f"exceeding per_language={per_language}."
            )
        remaining = per_language - len(forced)
        pool = pool_by_lang[lang]
        if len(pool) < remaining:
            raise ValueError(
                f"Not enough remaining cases for language {lang!r}: "
                f"need {remaining}, found {len(pool)}."
            )
        chosen = list(forced)
        if remaining > 0:
            chosen.extend(rng.sample(pool, remaining))
        selected.extend(chosen)

    selected.sort(key=lambda r: int(r["sequence"]))
    return selected


def build_invoice_html(raw_text: str) -> str:
    """Render ONLY raw_text into a minimal UTF-8 HTML document using Nirmala UI."""
    escaped = html.escape(raw_text, quote=True)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      background: #ffffff;
      color: #111111;
      overflow: hidden;
    }}
    .page {{
      padding: 64px 72px;
      width: 100%;
    }}
    pre {{
      margin: 0;
      font-family: "Nirmala UI", sans-serif;
      font-size: 22px;
      line-height: 1.55;
      white-space: pre-wrap;
      word-break: break-word;
      overflow-wrap: anywhere;
      color: #111111;
    }}
  </style>
</head>
<body>
  <div class="page">
    <pre>{escaped}</pre>
  </div>
</body>
</html>
"""


def screenshot_html_with_edge(
    *,
    edge_path: Path,
    html_path: Path,
    png_path: Path,
    user_data_dir: Path,
    width: int = VIEWPORT_WIDTH,
    height: int = VIEWPORT_HEIGHT,
) -> None:
    """Capture a headless Edge screenshot of html_path into png_path."""
    if not edge_path.is_file():
        raise FileNotFoundError(f"Edge executable not found: {edge_path}")

    cmd = [
        str(edge_path),
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        f"--user-data-dir={user_data_dir}",
        f"--window-size={width},{height}",
        f"--screenshot={png_path}",
        html_path.resolve().as_uri(),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Headless Edge failed (exit {proc.returncode}) for {html_path.name}: "
            f"{proc.stderr.strip()[:400]}"
        )
    if not png_path.is_file() or png_path.stat().st_size == 0:
        raise RuntimeError(f"Headless Edge produced no screenshot for {html_path.name}.")


def find_ink_bbox_and_check_margins(img: Image.Image, case_id: str) -> tuple[int, int, int, int]:
    """Verify >= MIN_SCREENSHOT_MARGIN_PX white margin on all four sides; return ink bbox."""
    rgb = img.convert("RGB")
    # Build mask where any pixel darker than NON_WHITE_THRESHOLD is 255.
    gray = rgb.convert("L")
    mask = gray.point(lambda p: 255 if p < NON_WHITE_THRESHOLD else 0)
    bbox = mask.getbbox()
    if bbox is None:
        raise RuntimeError(f"Screenshot appears completely blank for {case_id}.")

    left, top, right, bottom = bbox
    margin_left = left
    margin_top = top
    margin_right = rgb.width - right
    margin_bottom = rgb.height - bottom

    if min(margin_left, margin_top, margin_right, margin_bottom) < MIN_SCREENSHOT_MARGIN_PX:
        raise RuntimeError(
            f"Possible text cutoff for {case_id}: screenshot margins "
            f"left={margin_left}px top={margin_top}px right={margin_right}px "
            f"bottom={margin_bottom}px (minimum required: {MIN_SCREENSHOT_MARGIN_PX}px)."
        )
    return bbox


def build_clean_image(screenshot: Image.Image, bbox: tuple[int, int, int, int]) -> Image.Image:
    """Crop tightly to ink bbox and place on a crisp white canvas with uniform padding."""
    cropped = screenshot.convert("RGB").crop(bbox)
    return ImageOps.expand(cropped, border=CLEAN_PAD_PX, fill=(255, 255, 255))


def _make_lighting_gradient(
    size: tuple[int, int],
    rng: random.Random,
) -> Image.Image:
    """Build a subtle smooth uneven-lighting grayscale mask (values roughly 216..255)."""
    w, h = size
    # Choose random corner/side brightness multipliers in [0.85, 1.00].
    tl = rng.uniform(0.86, 1.00)
    tr = rng.uniform(0.86, 1.00)
    bl = rng.uniform(0.85, 0.99)
    br = rng.uniform(0.85, 0.99)

    grid = Image.new("L", (2, 2))
    grid.putdata(
        [
            int(round(tl * 255)),
            int(round(tr * 255)),
            int(round(bl * 255)),
            int(round(br * 255)),
        ]
    )
    return grid.resize((w, h), resample=Image.Resampling.BICUBIC)


def build_photo_image(clean_img: Image.Image, rng: random.Random) -> Image.Image:
    """Apply mild simulated phone-photo effects using Pillow only (no text drawing)."""
    img = clean_img.convert("RGB")

    # 1. Subtle uneven lighting via multiply gradient.
    grad = _make_lighting_gradient(img.size, rng)
    grad_rgb = Image.merge("RGB", (grad, grad, grad))
    img = ImageChops.multiply(img, grad_rgb)

    # 2. Mild brightness and contrast variation.
    img = ImageEnhance.Brightness(img).enhance(rng.uniform(0.93, 1.03))
    img = ImageEnhance.Contrast(img).enhance(rng.uniform(0.90, 1.02))

    # 3. Slight rotation with expand=True so no text/corners are cut off.
    sign = -1.0 if rng.random() < 0.5 else 1.0
    angle = sign * rng.uniform(0.8, 2.5)
    bg_tint = (
        rng.randint(236, 244),
        rng.randint(233, 241),
        rng.randint(226, 236),
    )
    img = img.rotate(
        angle,
        resample=Image.Resampling.BICUBIC,
        expand=True,
        fillcolor=bg_tint,
    )

    # 4. Mild optical blur.
    blur_radius = rng.uniform(0.4, 0.8)
    img = img.filter(ImageFilter.GaussianBlur(radius=blur_radius))

    # 5. Subtle sensor grain (centered around zero by shifting half-range).
    sigma = rng.uniform(6.0, 11.0)
    noise_l = Image.effect_noise(img.size, sigma)
    # Subtract centered dark noise and add centered bright noise gently.
    bright_noise = noise_l.point(lambda p: max(0, p - 128) // 2)
    dark_noise = noise_l.point(lambda p: max(0, 128 - p) // 2)
    img = ImageChops.add(img, Image.merge("RGB", (bright_noise, bright_noise, bright_noise)))
    img = ImageChops.subtract(img, Image.merge("RGB", (dark_noise, dark_noise, dark_noise)))

    return img


def save_jpeg_checked(img: Image.Image, path: Path, *, quality: int) -> int:
    img.convert("RGB").save(path, format="JPEG", quality=quality, optimize=True)
    size_bytes = path.stat().st_size
    if size_bytes >= MAX_JPEG_BYTES:
        raise RuntimeError(
            f"Saved JPEG exceeds 8 MB limit: {path.name} ({size_bytes} bytes)."
        )
    return size_bytes


def build_readme_md(total_cases: int, total_jpegs: int, seed: int) -> str:
    return f"""# ARTHIX Synthetic Invoice Images

## Contents

- **{total_jpegs} JPEG images** ({total_cases} cases × 2 variants: `clean` and `photo`),
  rendered from `raw_text` only in `data/synthetic/invoices.jsonl` via headless Microsoft Edge
  with Windows' `Nirmala UI` font.
- **`manifest.json`** — maps each image filename to `case_id`, `language`, and `variant`.

## Selection

- Fixed seed `{seed}` used to sample 6 cases per language (`en`, `hi`, `mr`, `mixed`),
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
"""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Render 24 synthetic invoices as clean and photo-like JPEGs."
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--edge-path", type=Path, default=DEFAULT_EDGE_PATH)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--per-language", type=int, default=PER_LANGUAGE_COUNT)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    all_cases = load_dataset(args.dataset)
    selected = select_cases(all_cases, per_language=args.per_language, seed=args.seed)

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest: dict[str, dict[str, str]] = {}
    effect_rng = random.Random(args.seed + 1)

    with tempfile.TemporaryDirectory(prefix="arthix_render_") as tmp:
        tmp_dir = Path(tmp)
        user_data_dir = tmp_dir / "edge_profile"
        user_data_dir.mkdir(parents=True, exist_ok=True)

        for idx, case in enumerate(selected, start=1):
            case_id = str(case["case_id"])
            language = str(case["language"])
            raw_text = str(case["raw_text"])

            html_path = tmp_dir / f"{case_id}.html"
            png_path = tmp_dir / f"{case_id}.png"
            html_path.write_text(build_invoice_html(raw_text), encoding="utf-8")

            screenshot_html_with_edge(
                edge_path=args.edge_path,
                html_path=html_path,
                png_path=png_path,
                user_data_dir=user_data_dir,
            )

            with Image.open(png_path) as shot:
                bbox = find_ink_bbox_and_check_margins(shot, case_id)
                clean_img = build_clean_image(shot, bbox)

            photo_img = build_photo_image(clean_img, effect_rng)

            clean_name = f"{case_id}_clean.jpg"
            photo_name = f"{case_id}_photo.jpg"
            clean_size = save_jpeg_checked(clean_img, out_dir / clean_name, quality=92)
            photo_size = save_jpeg_checked(photo_img, out_dir / photo_name, quality=78)

            manifest[clean_name] = {
                "case_id": case_id,
                "language": language,
                "variant": "clean",
            }
            manifest[photo_name] = {
                "case_id": case_id,
                "language": language,
                "variant": "photo",
            }
            print(
                f"[{idx:02d}/{len(selected):02d}] {case_id} ({language}) -> "
                f"{clean_name} ({clean_size:,} B), {photo_name} ({photo_size:,} B)"
            )

    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    readme_path = out_dir / "README.md"
    readme_path.write_text(
        build_readme_md(len(selected), len(manifest), args.seed),
        encoding="utf-8",
    )

    total_bytes = sum(p.stat().st_size for p in out_dir.iterdir() if p.is_file())
    print(f"Wrote {len(manifest)} JPEGs, {manifest_path.name}, and {readme_path.name} to {out_dir}")
    print(f"Total size of {out_dir}: {total_bytes:,} bytes ({total_bytes / (1024 * 1024):.2f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

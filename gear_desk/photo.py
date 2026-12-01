"""Read asset-tag barcodes from a photo someone posts in Slack ("I want to check out this" + photo).

Barcode decoding is done by zxing-cpp, offline and deterministic, not by the language model. The
model never guesses a tag from a picture: either the code reads a barcode that matches an asset,
or the bot says it couldn't.
"""
from __future__ import annotations

import io

try:
    import zxingcpp
    from PIL import Image, ImageOps
except ImportError:  # photo check-in is optional
    zxingcpp = None


def available() -> bool:
    return zxingcpp is not None


def read_codes(data: bytes) -> list[str]:
    """Every barcode / QR value in the image. Tries a few rotations and sizes, since phone photos of
    small stickers are often tilted or far away."""
    if not zxingcpp:
        return []
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("L")
    if max(img.size) > 2400:
        img.thumbnail((2400, 2400))
    found: list[str] = []
    for scale in (1.0, 2.0):
        base = img if scale == 1.0 else img.resize((int(img.width * scale), int(img.height * scale)))
        for angle in (0, 15, -15, 30, -30, 90):
            im = base if angle == 0 else base.rotate(angle, expand=True, fillcolor=255)
            for r in zxingcpp.read_barcodes(im):
                if r.text and r.text not in found:
                    found.append(r.text.strip())
            if found:
                return found
    return found


def match_tags(codes: list[str], rows: list[dict]) -> tuple[list[dict], list[str]]:
    """Codes that are asset tags -> (assets, unknown codes). Accepts small variations: leading zeros
    dropped by a scanner, a Code 39 check digit on the end, or a URL whose last part is the tag."""
    by_tag = {r["tag"]: r for r in rows}
    by_stripped = {r["tag"].lstrip("0"): r for r in rows}
    lengths = {len(t) for t in by_tag}
    hits, unknown = [], []
    for c in codes:
        cand = [c, c.rsplit("/", 1)[-1]]
        if c not in by_tag and len(c) - 1 in lengths and len(c) not in lengths:
            cand.append(c[:-1])  # Code 39 check digit: only when the code is one longer than every tag
        a = next((by_tag[x] for x in cand if x in by_tag), None) or next(
            (by_stripped[x.lstrip("0")] for x in cand if x.lstrip("0") and x.lstrip("0") in by_stripped), None)
        if a and a not in hits:
            hits.append(a)
        elif not a:
            unknown.append(c)
    return hits, unknown


def annotate(text: str, assets: list[dict], unknown: list[str]) -> str:
    """Add what the photo showed to the message the model reads."""
    notes = []
    if assets:
        notes.append("The attached photo shows asset tag(s): " + ", ".join(f"{a['tag']} ({a['name']})" for a in assets)
                     + '. "This", "it" or "these" in the message means these tags; use the tags as the items.')
    if unknown:
        notes.append("The photo also had barcode(s) that match no asset: " + ", ".join(unknown) + ".")
    return (text.strip() + "\n\n" + " ".join(notes)).strip() if notes else text

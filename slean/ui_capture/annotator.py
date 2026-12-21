"""Draw high-contrast frames + globally unique ID badges ([M-01], [S-05] ...) on real
screenshots captured from the running application.

Only real window pixels are annotated.  A screen that has no real capture is listed in
``manual_screenshot_guide.json`` instead of being replaced by a wireframe.

Colour code: red = control is dead / bound to a missing handler (known at extraction time),
blue = every other control.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from slean.common import CJK_FONT_CANDIDATES

RED = (220, 20, 60)
BLUE = (0, 102, 255)
TITLE_H = 30
MARGIN = 16

try:  # optional dependency
    from PIL import Image, ImageDraw, ImageFont  # type: ignore

    HAVE_PIL = True
except ImportError:  # pragma: no cover - exercised only without Pillow
    HAVE_PIL = False


def _font(size: int):
    for p in CJK_FONT_CANDIDATES + [os.environ.get("SLEAN_FONT", "")]:
        if p and Path(p).exists():
            try:
                return ImageFont.truetype(p, size), True
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size), False
    except TypeError:
        return ImageFont.load_default(), False


def annotate_image(img, items: list[dict], offset=(0, 0), sx: float = 1.0, sy: float = 1.0) -> None:
    d = ImageDraw.Draw(img)
    font, _ = _font(13)
    ox, oy = offset
    occupied = []
    for item in items:
        if item.get("bbox"):
            x,y,w,h = item["bbox"]
            occupied.append((ox+x*sx,oy+y*sy,ox+(x+w)*sx,oy+(y+h)*sy))
    for it in items:
        if not it.get("bbox"):
            continue
        x, y, bw, bh = it["bbox"]
        x0, y0 = ox + x * sx, oy + y * sy
        x1, y1 = x0 + bw * sx, y0 + bh * sy
        color = RED if it.get("status") in ("dead_port", "unresolved_slot") else BLUE
        d.rectangle([x0 - 2, y0 - 2, x1 + 2, y1 + 2], outline=color, width=3)
        badge = f"[{it['port_id']}]"
        try:
            tw = d.textlength(badge, font=font)
        except AttributeError:  # very old Pillow
            tw = 8 * len(badge)
        width = int(tw+9)
        candidates = [(x0-2,y0-21),(x1+2,(y0+y1)/2-9),
                      (x0-2,y1+2),(x0-width-2,(y0+y1)/2-9),
                      (x1-width,y0-21),(x1-width,y1+2)]
        def overlap(pos):
            a,b=pos
            return sum(max(0,min(a+width,r)-max(a,l))*max(0,min(b+19,d)-max(b,t))
                       for l,t,r,d in occupied)
        choices = [(max(0,min(int(x),img.width-width)), max(0,min(int(y),img.height-19))) for x,y in candidates]
        bx0,by0=min(choices,key=overlap)
        occupied.append((bx0,by0,bx0+width,by0+19))
        it["badge"]=[bx0,by0,width,19]
        d.rectangle([bx0, by0, bx0 + tw + 8, by0 + 18], fill=color)
        d.text((bx0 + 4, by0 + 2), badge, fill=(255, 255, 255), font=font)


def annotate_real_png(src: Path, screen: dict, items: list[dict], out: Path) -> Path:
    if out.suffix.lower() != ".png":
        out = out.with_suffix(".png")
    img = Image.open(src).convert("RGB")
    geo_path = src.with_suffix(".geometry.json")
    meta = None
    if geo_path.exists():
        try:
            meta = json.loads(geo_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
    logical = (meta or {}).get("_size") if isinstance(meta, dict) else None
    if logical and logical[0] and logical[1] and (logical[0] <= img.size[0] or logical[1] <= img.size[1]):
        try:
            img = img.resize((int(logical[0]), int(logical[1])), Image.LANCZOS)
        except Exception:
            pass
    sw, sh = (logical if logical else None) or screen.get("size") or img.size
    sx, sy = img.size[0] / float(sw or img.size[0]), img.size[1] / float(sh or img.size[1])
    annotate_image(img, items, (0, 0), sx, sy)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out


def render_screen(screen: dict, items: list[dict], out: Path, real: Path | None = None) -> tuple[Path, str]:
    """Annotate a real live screenshot. There is no wireframe/manual fallback mode."""
    if real is None or not real.exists():
        raise FileNotFoundError("no live screenshot captured for %s" % screen.get("screen_id"))
    if not HAVE_PIL:
        raise RuntimeError("Pillow is required to annotate live screenshots")
    return annotate_real_png(real, screen, items, out), "real_annotated"

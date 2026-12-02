"""The look the overlays are drawn in.

Kept in its own module and loaded from disk rather than written into the
drawing code, because the palette below is one show's branding, not a law. The
defaults are measured from a real edit; `brand.json` in the data folder
overrides any of them, and a Brand screen will eventually write that file.

Fonts are bundled rather than downloaded or borrowed from the system: an
overlay that renders in Poppins on one machine and Arial on another is not the
same overlay, and the whole point of these is that they look deliberate.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import edition
from .config import DATA_ROOT, PROJECT_ROOT

BRAND_DIR = DATA_ROOT / "brand"
BRAND_FILE = BRAND_DIR / "brand.json"
FONT_DIR = PROJECT_ROOT / "assets" / "fonts"

# What a build SHIPS with — a snapshot `installer\build.bat child` takes of
# whatever you have configured on the Brand screen at the moment you cut a
# child release. It sits between the generic code defaults and a machine's
# own override file: a fresh install of a child build has no override file
# yet, so this is what it shows until (if ever) someone edits it by hand
# outside the app. A parent build reads it the same way, which just means
# "what I last snapshotted" rather than anything mysterious.
BUNDLED_DIR = PROJECT_ROOT / "assets" / "brand-defaults"
BUNDLED_FILE = BUNDLED_DIR / "brand.json"


def _bundled_theme() -> dict:
    try:
        if BUNDLED_FILE.exists():
            raw = json.loads(BUNDLED_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}

# Measured from the reference edit, not invented: card background, the orange
# rail and kicker, the ghost numeral behind the number, and the muted blue of
# an unreached progress dash.
DEFAULTS: dict = {
    "name": "",                    # show name on cards; blank hides the footer
    "tagline": "",
    "accent": "#F48D2A",
    "accent_ink": "#101827",       # text on top of the accent colour
    "card_bg": "#0B1729",
    "panel_bg": "#0B1729",
    "panel_alpha": 0.90,           # panels sit over video, cards do not
    "ink": "#FFFFFF",
    "muted": "#8A97AB",
    "ghost": "#112139",            # the giant number behind the card text
    "dim": "#2B3651",              # a progress dash not reached yet
    "font": "Poppins",
}

_WEIGHT_FILES = {
    "bold": "Bold",
    "semibold": "SemiBold",
    "medium": "Medium",
    "regular": "Regular",
}

# Only used if the bundled fonts are missing — a source checkout without the
# assets folder, say. The result will not match the reference, which is why
# the fonts are committed rather than left to the machine.
_SYSTEM_FALLBACKS = {
    "bold": ["arialbd.ttf", "DejaVuSans-Bold.ttf", "seguisb.ttf"],
    "semibold": ["seguisb.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"],
    "medium": ["segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"],
    "regular": ["segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"],
}


def load() -> dict:
    out = dict(DEFAULTS)
    out.update({k: v for k, v in _bundled_theme().items() if k in DEFAULTS})
    try:
        if BRAND_FILE.exists():
            raw = json.loads(BRAND_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                out.update({k: v for k, v in raw.items() if k in DEFAULTS})
    except Exception:
        pass                      # a broken brand file must not stop a render
    return out


def save(patch: dict) -> dict:
    if not edition.is_parent():
        # Never reached through the API — the routes refuse this first — but
        # a child build is not meant to end up with its own override file
        # sitting next to the one the installer shipped, so the guard lives
        # here too rather than only at the edge.
        raise BrandError("This build follows its publisher's brand.")
    current = load()
    current.update({k: v for k, v in (patch or {}).items() if k in DEFAULTS})
    BRAND_DIR.mkdir(parents=True, exist_ok=True)
    BRAND_FILE.write_text(json.dumps(current, indent=1), encoding="utf-8")
    return current


def font_path(weight: str = "bold") -> str:
    weight = weight if weight in _WEIGHT_FILES else "regular"
    # A font you uploaded wins over the bundled one. Headings and body are
    # separate slots because a single file used for both loses the contrast
    # between a bold headline and the line underneath it, which is most of
    # what makes these cards read as designed rather than typed.
    slot = "heading" if weight in ("bold", "semibold") else "body"
    custom = BRAND_DIR / f"font-{slot}.ttf"
    if custom.exists():
        return str(custom)
    other = BRAND_DIR / f"font-{'body' if slot == 'heading' else 'heading'}.ttf"
    if other.exists():
        return str(other)

    # What the build shipped with, if a release snapshot included one —
    # between your own machine's override and the plain Poppins fallback.
    shipped = BUNDLED_DIR / f"font-{slot}.ttf"
    if shipped.exists():
        return str(shipped)
    shipped_other = BUNDLED_DIR / f"font-{'body' if slot == 'heading' else 'heading'}.ttf"
    if shipped_other.exists():
        return str(shipped_other)

    bundled = FONT_DIR / f"Poppins-{_WEIGHT_FILES[weight]}.ttf"
    if bundled.exists():
        return str(bundled)
    for name in _SYSTEM_FALLBACKS[weight]:
        for root in (Path("C:/Windows/Fonts"), Path("/usr/share/fonts"),
                     Path("/System/Library/Fonts")):
            candidate = root / name
            if candidate.exists():
                return str(candidate)
    return ""                     # the caller falls back to PIL's own font


def fonts_bundled() -> bool:
    return all((FONT_DIR / f"Poppins-{w}.ttf").exists()
               for w in _WEIGHT_FILES.values())


# ------------------------------------------------------------------ assets ---

# The pictures that make the app look like yours rather than like mine.
# Everything here has a generated default, so an empty brand folder is a
# complete app and uploading is always a replacement rather than a repair.
ASSETS: dict[str, dict] = {
    "logo": {
        "label": "Logo",
        "note": "Sits in the corner of the app, beside the name. A wide "
                "transparent PNG works best.",
        "max": (1200, 400),
        "shown": (360, 120),
    },
    "favicon": {
        "label": "Tab icon",
        "note": "The little square in the browser tab and on a bookmark.",
        "max": (512, 512),
        "shown": (128, 128),
    },
    "og": {
        "label": "Link preview",
        "note": "What a chat app or a social site shows when someone pastes a "
                "link to this. 1200 by 630 is the size everything expects.",
        "max": (1600, 840),
        "shown": (600, 315),
    },
}

FONT_SLOTS = {
    "heading": {"label": "Headings", "weights": ("bold", "semibold")},
    "body": {"label": "Body text", "weights": ("medium", "regular")},
}

MAX_ASSET_BYTES = 8 * 1024 * 1024
MAX_FONT_BYTES = 4 * 1024 * 1024


class BrandError(RuntimeError):
    pass


def asset_path(name: str) -> Path | None:
    """Your own override file — never the generic default, never what the
    build shipped with. Used by the Brand screen to say "Yours" vs not."""
    p = BRAND_DIR / f"{name}.png"
    return p if name in ASSETS and p.exists() else None


def has_asset(name: str) -> bool:
    """Whether the header/page actually has a picture to show for `name` —
    your own override, or one the build shipped with."""
    if asset_path(name) is not None:
        return True
    return name in ASSETS and (BUNDLED_DIR / f"{name}.png").exists()


def brand_font_path(slot: str) -> Path | None:
    p = BRAND_DIR / f"font-{slot}.ttf"
    return p if slot in FONT_SLOTS and p.exists() else None


def save_asset(name: str, data: bytes) -> dict:
    """Store an uploaded picture, normalised to PNG.

    Converted rather than kept as-is on purpose: it means one format to serve,
    transparency survives, and a 12 MB camera JPEG does not become the app's
    tab icon. It also proves the file really is an image before it is written.
    """
    if name not in ASSETS:
        raise BrandError(f"Unknown brand image: {name}")
    if len(data) > MAX_ASSET_BYTES:
        raise BrandError("That image is larger than 8 MB.")

    from io import BytesIO

    from PIL import Image, UnidentifiedImageError

    try:
        img = Image.open(BytesIO(data))
        img.load()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise BrandError(f"That file is not an image the app can read ({exc}).")

    img = img.convert("RGBA")
    img.thumbnail(ASSETS[name]["max"], Image.LANCZOS)
    BRAND_DIR.mkdir(parents=True, exist_ok=True)
    out = BRAND_DIR / f"{name}.png"
    img.save(out, "PNG", optimize=True)
    return {"name": name, "width": img.width, "height": img.height,
            "bytes": out.stat().st_size}


def remove_asset(name: str) -> bool:
    p = BRAND_DIR / f"{name}.png"
    if name in ASSETS and p.exists():
        p.unlink()
        return True
    return False


def save_font(slot: str, data: bytes, filename: str = "") -> dict:
    if slot not in FONT_SLOTS:
        raise BrandError(f"Unknown font slot: {slot}")
    if len(data) > MAX_FONT_BYTES:
        raise BrandError("That font file is larger than 4 MB.")
    if not str(filename).lower().endswith((".ttf", ".otf")):
        raise BrandError("Use a .ttf or .otf font file.")

    from io import BytesIO

    from PIL import ImageFont

    try:
        probe = ImageFont.truetype(BytesIO(data), 32)
        family = (probe.getname() or ("", ""))[0]
    except Exception as exc:
        raise BrandError(f"That font could not be loaded ({exc}).")

    BRAND_DIR.mkdir(parents=True, exist_ok=True)
    (BRAND_DIR / f"font-{slot}.ttf").write_bytes(data)
    return {"slot": slot, "family": family or filename}


def remove_font(slot: str) -> bool:
    p = BRAND_DIR / f"font-{slot}.ttf"
    if slot in FONT_SLOTS and p.exists():
        p.unlink()
        return True
    return False


def _stamp(p: Path | None) -> int:
    try:
        return int(p.stat().st_mtime) if p else 0
    except OSError:
        return 0


def describe() -> dict:
    """Everything the Brand screen needs, in one reply."""
    theme = load()
    assets = {}
    for name, spec in ASSETS.items():
        p = asset_path(name)
        assets[name] = {
            "label": spec["label"],
            "note": spec["note"],
            "shown": list(spec["shown"]),
            "custom": p is not None,
            # Changes whenever the file does, so the browser stops showing the
            # picture you just replaced.
            "v": _stamp(p),
        }
    fonts = {}
    for slot, spec in FONT_SLOTS.items():
        p = brand_font_path(slot)
        fonts[slot] = {"label": spec["label"], "custom": p is not None,
                       "v": _stamp(p)}
    return {
        "theme": theme,
        "defaults": dict(DEFAULTS),
        "assets": assets,
        "fonts": fonts,
        "bundled_font": "Poppins" if fonts_bundled() else "a system font",
        "folder": str(BRAND_DIR),
    }


def reset() -> dict:
    """Back to the built-in look. Pictures and fonts you added are removed."""
    for name in ASSETS:
        remove_asset(name)
    for slot in FONT_SLOTS:
        remove_font(slot)
    if BRAND_FILE.exists():
        BRAND_FILE.unlink()
    return load()


# ---------------------------------------------------------------- defaults ---

# Drawn rather than shipped as files. A tab icon and a link preview generated
# from the colours you already picked are right from the moment you change
# them, and there is no placeholder PNG sitting in the repo going stale.

def _rgba(hex_colour: str, alpha: float = 1.0):
    h = str(hex_colour or "#000000").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except (ValueError, IndexError):
        r = g = b = 0
    return r, g, b, max(0, min(255, int(round(alpha * 255))))


def _initial(theme: dict) -> str:
    name = (theme.get("name") or "Softcut").strip()
    return (name[:1] or "S").upper()


def default_favicon(size: int = 256):
    from PIL import Image, ImageDraw, ImageFont

    theme = load()
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=int(size * 0.22),
                        fill=_rgba(theme["card_bg"]))
    d.rounded_rectangle([int(size * 0.14), int(size * 0.58),
                         int(size * 0.86), int(size * 0.70)],
                        radius=int(size * 0.06), fill=_rgba(theme["accent"]))
    try:
        font = ImageFont.truetype(font_path("bold"), int(size * 0.46))
    except Exception:
        font = ImageFont.load_default(int(size * 0.46))
    letter = _initial(theme)
    bb = font.getbbox(letter)
    d.text(((size - (bb[2] - bb[0])) / 2 - bb[0], int(size * 0.14) - bb[1]),
           letter, font=font, fill=_rgba(theme["ink"]))
    return img


def default_og(width: int = 1200, height: int = 630):
    from PIL import Image, ImageDraw, ImageFont

    theme = load()
    img = Image.new("RGBA", (width, height), _rgba(theme["card_bg"]))
    d = ImageDraw.Draw(img)
    pad = int(width * 0.075)
    rail = max(4, int(width * 0.006))

    def font(weight, size):
        try:
            return ImageFont.truetype(font_path(weight), size)
        except Exception:
            return ImageFont.load_default(size)

    name = (theme.get("name") or "Softcut").strip()
    tagline = (theme.get("tagline")
               or "Clean up messy speech, softly.").strip()
    big = font("bold", int(height * 0.14))
    small = font("medium", int(height * 0.062))

    block_h = height * 0.14 * 1.2 + height * 0.05 + height * 0.062 * 1.3
    top = (height - block_h) / 2
    d.rectangle([pad, top, pad + rail, top + block_h], fill=_rgba(theme["accent"]))
    x = pad + rail + int(width * 0.035)
    d.text((x, top), name, font=big, fill=_rgba(theme["ink"]))
    d.text((x, top + height * 0.14 * 1.2 + height * 0.05), tagline,
           font=small, fill=_rgba(theme["muted"]))

    logo = asset_path("logo")
    if logo:
        try:
            mark = Image.open(logo).convert("RGBA")
            mark.thumbnail((int(width * 0.18), int(height * 0.14)), Image.LANCZOS)
            img.alpha_composite(mark, (width - pad - mark.width, pad))
        except Exception:
            pass
    return img


def default_logo(width: int = 360, height: int = 120):
    """There isn't one. The header falls back to the name as text."""
    return None


def asset_bytes(name: str) -> tuple[bytes, str]:
    """The picture to serve for `name` — yours, then what the build
    shipped with, then one drawn from the colours above."""
    from io import BytesIO

    p = asset_path(name)
    if p:
        return p.read_bytes(), "image/png"
    shipped = BUNDLED_DIR / f"{name}.png"
    if name in ASSETS and shipped.exists():
        return shipped.read_bytes(), "image/png"
    img = {"favicon": default_favicon, "og": default_og}.get(name)
    if img is None:
        raise BrandError(f"No image for {name}.")
    buf = BytesIO()
    img().save(buf, "PNG", optimize=True)
    return buf.getvalue(), "image/png"


def version() -> int:
    """One number that changes when anything about the look changes.

    Used to bust the browser's cache for the tab icon and the link preview,
    which are both generated and would otherwise keep showing yesterday's
    colours.
    """
    stamps = [_stamp(BRAND_FILE if BRAND_FILE.exists() else None),
              _stamp(BUNDLED_FILE if BUNDLED_FILE.exists() else None)]
    stamps += [_stamp(asset_path(n)) for n in ASSETS]
    stamps += [_stamp(BUNDLED_DIR / f"{n}.png") for n in ASSETS]
    stamps += [_stamp(brand_font_path(s)) for s in FONT_SLOTS]
    return max(stamps) if stamps else 0

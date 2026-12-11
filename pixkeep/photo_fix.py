"""
"Auto" brightness / shadow lift for dark photos (Pillow only, no numpy)

Modes (user setting `photo_fix`):
    off     - never touch pixels
    auto    - only fix photos with dark shadows or a dark overall exposure
    always  - lift shadows on every photo (at least a mild lift)

How: a single per-channel tone curve (look-up table) built from a small
thumbnail's statistics — black point trimmed, then a shadow-lift curve whose
strength is chosen so the 20th-percentile (shadow) brightness reaches
TARGET_P20. Judging by shadows rather than the median matters for scenes like
a dark foreground under a bright sky, where the median looks "normal".
White stays white, so highlights are not blown. Applied with Image.point(), so memory stays ~2-3x the image size.

Only JPEG/PNG in plain RGB are handled; everything else is left untouched.
JPEG is re-saved at quality 95 with the original EXIF + ICC profile (EXIF is
removed afterwards by the normal metadata-cleaning step if that is enabled).

normalize_orientation(): rotates pixels according to the EXIF Orientation tag
(used when metadata cleaning is on, since cleaning drops that tag).
"""
import os

from PIL import Image, ImageOps, ImageStat, JpegImagePlugin

DARK_P20 = 56           # auto mode: 20th-percentile luma below this = dark shadows
DARK_MEDIAN = 85        # ...or median luma below this = dark photo
TARGET_P20 = 82         # shadow lift tries to bring the 20th percentile here
MAX_STRENGTH = 3.5      # cap on lift (limits noise blow-up)
ALWAYS_MIN_STRENGTH = 1.0  # "always" mode: at least this much lift
MAX_PIXELS = 24_000_000  # skip anything bigger: a decoded RGB frame ×2 ≈ 150 MB, the host has 512 MB
JPEG_QUALITY = 95


def _build_lut(black: int, strength: float) -> list[int]:
    """Shadow-lift curve on x in [0,1] (after black-point trim):
        y = x * (1 + s * (1 - x)^3)
    y(0)=0 and y(1)=1 (highlights untouched), strongest push in the shadows
    and lower mids, monotonic for s <= 3.9."""
    span = max(255 - black, 1)
    lut = []
    for v in range(256):
        x = max(v - black, 0) / span
        y = x * (1 + strength * (1 - x) ** 3)
        lut.append(min(255, round(255 * y)))
    return lut


def _strength_for(p20: float) -> float:
    """Solve y(q) = TARGET_P20/255 for s, where q is the shadow level."""
    q = max(p20, 8) / 255
    t = TARGET_P20 / 255
    if t <= q:
        return 0.0
    return min((t / q - 1) / (1 - q) ** 3, MAX_STRENGTH)


def normalize_orientation(src: str, dst: str) -> bool:
    """Bakes the EXIF Orientation tag into the pixels (writes dst) when the
    photo isn't stored upright. Needed before metadata cleaning: `exiftool
    -all=` also deletes the Orientation tag, which would leave portrait
    shots lying on their side. Returns True if dst was written.
    JPEG is re-saved at quality 95 (same chroma sampling + ICC profile).
    Photos above MAX_PIXELS are NOT decoded (a 50 MP frame needs ~300 MB for
    this); strip_exif keeps their Orientation tag instead, which is lossless."""
    try:
        with Image.open(src) as im:
            fmt = im.format
            if fmt not in ("JPEG", "PNG"):
                return False
            if (im.getexif().get(0x0112) or 1) == 1:
                return False
            if im.size[0] * im.size[1] > MAX_PIXELS:
                return False
            im.load()
            kwargs = {}
            icc = im.info.get("icc_profile")
            if icc:
                kwargs["icc_profile"] = icc
            sub = JpegImagePlugin.get_sampling(im) if fmt == "JPEG" else -1
            out = ImageOps.exif_transpose(im)
            if fmt == "JPEG":
                if sub != -1:
                    kwargs["subsampling"] = sub
                out.save(dst, "JPEG", quality=JPEG_QUALITY, **kwargs)
            else:
                out.save(dst, "PNG", **kwargs)
        return True
    except Exception:
        if os.path.exists(dst):
            try:
                os.remove(dst)
            except OSError:
                pass
        return False


def fix_photo(src: str, dst: str, mode: str) -> dict:
    """Returns {"edited": bool, "note": str}. Writes dst only when edited."""
    if mode not in ("auto", "always"):
        return {"edited": False, "note": "off"}
    try:
        with Image.open(src) as probe:
            fmt = probe.format
            size = probe.size
            if fmt not in ("JPEG", "PNG"):
                return {"edited": False, "note": f"unsupported format {fmt}"}
            if probe.mode != "RGB":
                return {"edited": False, "note": f"unsupported mode {probe.mode}"}
            if size[0] * size[1] > MAX_PIXELS:
                return {"edited": False, "note": "too large"}
            thumb = probe.copy() if fmt == "PNG" else probe
            if fmt == "JPEG":
                probe.draft("RGB", (320, 320))   # fast, low-memory decode
                thumb = probe.convert("L")
            else:
                thumb = thumb.convert("L")
            thumb.thumbnail((320, 320))
            median = ImageStat.Stat(thumb).median[0]
            hist = thumb.histogram()
            total = sum(hist)

            def _pct(frac: float) -> int:
                acc = 0
                for i, c in enumerate(hist):
                    acc += c
                    if acc >= total * frac:
                        return i
                return 255

            black = min(_pct(0.01), 12)
            p20 = _pct(0.20)

        if mode == "auto" and p20 >= DARK_P20 and median >= DARK_MEDIAN:
            return {"edited": False, "note": f"not dark (p20 {p20}, median {int(median)})"}

        strength = _strength_for(p20)
        if mode == "always":
            strength = max(strength, ALWAYS_MIN_STRENGTH)
        if strength < 0.15 and black == 0:
            return {"edited": False, "note": f"no change needed (p20 {p20})"}

        lut = _build_lut(black, strength) * 3
        with Image.open(src) as im:
            im.load()
            out = im.point(lut)
            kwargs = {}
            icc = im.info.get("icc_profile")
            if icc:
                kwargs["icc_profile"] = icc
            if fmt == "JPEG":
                exif = im.info.get("exif")
                if exif:
                    kwargs["exif"] = exif
                sub = JpegImagePlugin.get_sampling(im)  # keep original chroma sampling
                if sub != -1:
                    kwargs["subsampling"] = sub
                out.save(dst, "JPEG", quality=JPEG_QUALITY, **kwargs)
            else:
                out.save(dst, "PNG", optimize=False, **kwargs)
        return {"edited": True,
                "note": f"shadows lifted (p20 {p20}, median {int(median)}, strength {strength:.2f})"}
    except Exception as e:  # corrupt file, unsupported variant, etc.
        if os.path.exists(dst):
            try:
                os.remove(dst)
            except OSError:
                pass
        return {"edited": False, "note": f"skipped: {e}"[:120]}

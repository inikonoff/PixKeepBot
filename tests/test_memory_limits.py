"""Guard rails for the 512 MB host: big photos must neither blow up memory nor
end up lying on their side after metadata cleaning."""
import asyncio
import shutil
import subprocess
from datetime import datetime, timezone

import pytest
from PIL import Image

from pixkeep import delivery, photo_fix, pipeline
from pixkeep.exif_utils import strip_exif
from pixkeep.media import MediaRef

needs_exiftool = pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool not installed")


def _portrait_jpeg(path, size=(100, 50)):
    exif = Image.Exif()
    exif[0x0112] = 6                       # stored sideways, meant to be shown rotated
    exif[0x010F] = "SecretMaker"           # Make: personal data that must be removed
    Image.new("L", size, 128).save(path, "JPEG", exif=exif)


def _tag(path, name):
    return subprocess.run(["exiftool", "-s3", "-n", f"-{name}", str(path)],
                          capture_output=True, text=True).stdout.strip()


def test_limits_stay_within_what_a_small_host_can_take():
    assert photo_fix.MAX_PIXELS <= 24_000_000
    assert pipeline.EXIF_CONCURRENCY <= 2
    assert delivery.UPLOAD_CONCURRENCY <= 2


@needs_exiftool
def test_cleaning_keeps_only_the_orientation_tag(tmp_path):
    src, out = tmp_path / "a.jpg", tmp_path / "clean.jpg"
    _portrait_jpeg(src)
    strip_exif(str(src), str(out))
    assert _tag(out, "Orientation") == "6"
    assert _tag(out, "Make") == ""         # everything else is gone


@needs_exiftool
def test_photo_too_big_to_rotate_still_displays_upright(tmp_path, monkeypatch):
    monkeypatch.setattr(photo_fix, "MAX_PIXELS", 1000)         # the 100x50 test photo counts as "too big"
    src = tmp_path / "src.jpg"
    _portrait_jpeg(src)

    async def fake_download(ref, path):
        shutil.copy(src, path)

    monkeypatch.setattr(pipeline, "_download", fake_download)
    ref = MediaRef(kind="document", file_id="f", file_unique_id="u", name="big.jpg", size=1, message_id=1,
                   date=datetime(2026, 1, 1, tzinfo=timezone.utc))
    settings = {"clean_metadata": True, "photo_fix": "off", "anonymize_names": False}
    batch = asyncio.run(pipeline.prepare_batch([ref], settings, str(tmp_path / "work")))
    item = batch.items[0]
    assert not item.get("rotated")                              # too big: pixels untouched...
    assert _tag(item["upload_path"], "Orientation") == "6"      # ...so the tag tells viewers to rotate
    assert _tag(item["upload_path"], "Make") == ""


@needs_exiftool
def test_photo_within_limits_is_rotated_and_needs_no_tag(tmp_path):
    src, rot, out = tmp_path / "a.jpg", tmp_path / "rot.jpg", tmp_path / "clean.jpg"
    _portrait_jpeg(src)
    assert photo_fix.normalize_orientation(str(src), str(rot))
    strip_exif(str(rot), str(out))
    assert _tag(out, "Orientation") == ""
    with Image.open(out) as im:
        assert im.size == (50, 100)

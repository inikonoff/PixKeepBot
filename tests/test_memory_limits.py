"""Guards for the 512 MB host: big photos must not be decoded for rotation,
and the Orientation tag must survive metadata cleaning so they still display
upright."""
import shutil
import subprocess

import pytest
from PIL import Image

from pixkeep import photo_fix
from pixkeep.exif_utils import strip_exif


def _oriented_jpeg(path, size=(200, 100)):
    exif = Image.Exif()
    exif[0x0112] = 6   # rotate 90 CW
    Image.new("RGB", size, "gray").save(path, "JPEG", exif=exif)


def test_oversized_photo_is_not_decoded_for_rotation(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.jpg", tmp_path / "rot.jpg"
    _oriented_jpeg(src)
    monkeypatch.setattr(photo_fix, "MAX_PIXELS", 100)   # 200x100 is "too big"
    assert photo_fix.normalize_orientation(str(src), str(dst)) is False
    assert not dst.exists()


def test_normal_photo_is_still_rotated(tmp_path):
    src, dst = tmp_path / "a.jpg", tmp_path / "rot.jpg"
    _oriented_jpeg(src)
    assert photo_fix.normalize_orientation(str(src), str(dst)) is True
    assert Image.open(dst).size == (100, 200)


@pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool not installed")
def test_strip_exif_keeps_only_orientation(tmp_path):
    src, dst = tmp_path / "a.jpg", tmp_path / "clean.jpg"
    _oriented_jpeg(src)
    subprocess.run(["exiftool", "-q", "-overwrite_original", "-Make=Canon",
                    "-GPSLatitude=53.9", "-GPSLatitudeRef=N", str(src)], check=True)
    strip_exif(str(src), str(dst))
    out = subprocess.run(["exiftool", "-s", "-Make", "-GPSLatitude", "-Orientation", str(dst)],
                         capture_output=True, text=True, check=True).stdout
    assert "Orientation" in out
    assert "Make" not in out and "GPS" not in out

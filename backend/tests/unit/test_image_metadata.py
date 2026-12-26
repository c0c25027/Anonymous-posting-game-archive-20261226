"""画像の付加情報の除去。情報は消え、画素と向きは変わらない。"""
import io

import pytest
from PIL import Image, ImageOps

from bot.utils.image_metadata import sniff, strip
from tests.media_files import SECRETS, image_bytes, picture


def pixels(data: bytes) -> bytes:
    """見た目どおりの向きにした画素を返す。"""
    return ImageOps.exif_transpose(Image.open(io.BytesIO(data)).convert("RGB")).tobytes()


@pytest.mark.parametrize("fmt,ext,save", [
    ("JPEG", "jpg", {}), ("JPEG", "jpg", {"progressive": True}), ("PNG", "png", {}), ("GIF", "gif", {}),
    ("WEBP", "webp", {}), ("WEBP", "webp", {"lossless": True})])
def test_metadata_is_removed_and_pixels_are_kept(fmt, ext, save):
    data = image_bytes(fmt, **save)
    assert any(s in data for s in SECRETS), "確認の前提: 元の画像には情報が入っている"
    out = strip(data)
    assert not any(s in out for s in SECRETS) and sniff(out) == ext
    assert pixels(out) == pixels(data)
    assert strip(out) == out                                              # 2回かけても同じ


@pytest.mark.parametrize("orientation", range(2, 9))
def test_photo_is_not_shown_sideways(orientation):
    data = image_bytes("JPEG", orientation)
    out = strip(data)
    assert pixels(out) == pixels(data) and dict(Image.open(io.BytesIO(out)).getexif()) == {0x0112: orientation}


def test_animations_keep_their_frames():
    frames = [picture(), picture().transpose(Image.Transpose.FLIP_LEFT_RIGHT)]
    for fmt, extra in (("GIF", {"comment": b"YAMADA_TARO", "loop": 0}), ("WEBP", {"exif": b"Exif\0\0YAMADA_TARO"}),
                       ("PNG", {})):
        buf = io.BytesIO()
        frames[0].save(buf, fmt, save_all=True, append_images=frames[1:], duration=100, **extra)
        out = strip(buf.getvalue())
        assert Image.open(io.BytesIO(out)).n_frames == 2 and b"YAMADA" not in out, fmt


def test_data_after_the_image_is_dropped():
    """画像の後ろに付け足されたファイル(動く写真の動画など)は残さない。"""
    for fmt in ("JPEG", "PNG", "GIF"):
        assert b"HIDDEN_VIDEO" not in strip(image_bytes(fmt) + b"HIDDEN_VIDEO")


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "GIF", "WEBP"])
def test_broken_files_are_refused_not_passed_through(fmt):
    data = image_bytes(fmt)
    for size in (12, 20, len(data) // 2, len(data) - 3):
        with pytest.raises(ValueError):
            strip(data[:size])
    with pytest.raises(ValueError):
        strip(b"MZ\x90\x00 this is not an image")

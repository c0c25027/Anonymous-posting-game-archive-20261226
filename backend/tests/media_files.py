"""テスト用の、付加情報を入れた画像・音声・動画を作ります。実在の人の情報は使いません。"""
from __future__ import annotations

import io
import shutil
import subprocess
import types
from pathlib import Path

from PIL import Image, PngImagePlugin

SECRETS = (b"YAMADA_TARO", b"SECRET_TITLE", b"+35.6")
AUDIO = ("mp3", "m4a", "wav", "ogg", "opus", "flac", "aac")
VIDEO = ("mp4", "mov", "m4v", "webm", "mkv")
HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def attachment(data: bytes, filename: str, content_type: str | None = None):
    """Discord の添付の代わりになるものを作ります。"""
    async def save(path):
        Path(path).write_bytes(data)
    return types.SimpleNamespace(filename=filename, content_type=content_type, size=len(data), save=save)


def picture() -> Image.Image:
    """左右の色が違う、小さな絵を作ります(向きが分かるようにするためです)。"""
    image = Image.new("RGB", (40, 24), (200, 30, 30))
    image.paste((30, 30, 200), (20, 0, 40, 24))
    return image


def image_bytes(fmt: str, orientation: int | None = None, **save) -> bytes:
    """作者名などを入れた画像を作ります。

    Args:
        fmt: 'JPEG' / 'PNG' / 'GIF' / 'WEBP' です。
        orientation: 写真の向きです(JPEG・WebP)。
        save: Pillow の save() に渡す引数です。
    """
    out = io.BytesIO()
    if fmt in ("JPEG", "WEBP"):
        exif = Image.Exif()
        exif[0x013B], exif[0x010E] = "YAMADA_TARO", "SECRET_TITLE"
        if orientation:
            exif[0x0112] = orientation
        save["exif"] = exif
        if fmt == "JPEG":
            save.setdefault("comment", b"YAMADA_TARO")
    elif fmt == "PNG":
        info = PngImagePlugin.PngInfo()
        info.add_text("Author", "YAMADA_TARO")
        info.add_itxt("Title", "SECRET_TITLE")
        save["pnginfo"] = info
    elif fmt == "GIF":
        save["comment"] = b"YAMADA_TARO"
    picture().save(out, fmt, **save)
    return out.getvalue()


def ffmpeg(*args: str) -> None:
    """ffmpeg を実行します。失敗したら例外を出します。"""
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def make_av(folder: Path, ext: str) -> bytes:
    """曲名・作者名・場所を入れた、1秒の音声か動画を作ります。"""
    dest = folder / f"src.{ext}"
    tags = ["-metadata", "title=SECRET_TITLE", "-metadata", "artist=YAMADA_TARO"]
    tone = ["-f", "lavfi", "-i", "sine=440:d=1"]
    if ext in AUDIO:
        if ext == "mp3":  # ジャケット画像つきの曲を再現します
            cover = folder / "cover.jpg"
            cover.write_bytes(image_bytes("JPEG"))
            ffmpeg(*tone, "-i", str(cover), "-map", "0", "-map", "1", "-disposition:v", "attached_pic", *tags, str(dest))
        else:
            ffmpeg(*tone, *tags, str(dest))
        return dest.read_bytes()
    codecs = ["-c:v", "libvpx", "-c:a", "libopus"] if ext == "webm" else ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    place = [] if ext in ("webm", "mkv") else ["-metadata", "location=+35.6+139.6/"]
    ffmpeg("-f", "lavfi", "-i", "testsrc=s=64x48:r=10:d=1", *tone, *codecs, *tags, *place, str(dest))
    return dest.read_bytes()


def probe(path: str) -> str:
    """映像・音声の形式と長さを、文字列で返します。"""
    return subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name:format=duration",
                           "-of", "csv=p=0", path], capture_output=True, text=True, check=True).stdout

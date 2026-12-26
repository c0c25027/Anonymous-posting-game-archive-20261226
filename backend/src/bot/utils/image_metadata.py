"""画像から、撮影場所・端末名などの付加情報を取り除きます。画素は変えません(再圧縮しません)。

対応する形式は JPEG・PNG・GIF・WebP です。JPEG と WebP の向き(Orientation)だけは、写真が横倒しに
表示されないように残します。形式として読めないものは ValueError にし、付加情報を残したまま通しません。
"""
from __future__ import annotations

import struct

_PNG = b"\x89PNG\r\n\x1a\n"
# PNG で残す補助チャンクです(表示に必要なもの)。文字情報・EXIF・更新日時などは残しません。
_PNG_KEEP = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"iCCP", b"cICP", b"bKGD",
             b"pHYs", b"sBIT", b"acTL", b"fcTL", b"fdAT"}


def sniff(data: bytes) -> str | None:
    """先頭のバイト列から、画像の形式(拡張子)を判定します。

    Args:
        data: ファイルの中身(先頭だけでも構いません)です。

    Returns:
        'jpg' / 'png' / 'gif' / 'webp' です。どれでもなければ None です。
    """
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(_PNG):
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def strip(data: bytes) -> bytes:
    """画像から付加情報を取り除きます。

    Args:
        data: 画像ファイルの中身です。

    Returns:
        付加情報を取り除いた中身です。

    Raises:
        ValueError: 対応していない形式、または壊れているときです。
    """
    kind = sniff(data)
    if kind is None:
        raise ValueError("unsupported image")
    try:
        return {"jpg": _strip_jpeg, "png": _strip_png, "gif": _strip_gif, "webp": _strip_webp}[kind](data)
    except (IndexError, struct.error) as e:
        raise ValueError("broken image") from e


def _orientation(tiff: bytes) -> int | None:
    """EXIF(TIFF 形式)から、写真の向き(2〜8)だけを読み取ります。ふつうの向きや、読めないときは None です。"""
    try:
        order = {b"II": "<", b"MM": ">"}[tiff[:2]]
        offset = struct.unpack(order + "I", tiff[4:8])[0]
        count = struct.unpack(order + "H", tiff[offset:offset + 2])[0]
        for i in range(min(count, 512)):
            entry = tiff[offset + 2 + i * 12:offset + 14 + i * 12]
            if struct.unpack(order + "H", entry[:2])[0] == 0x0112:
                value = struct.unpack(order + "H", entry[8:10])[0]
                return value if 2 <= value <= 8 else None
    except (KeyError, struct.error):
        return None
    return None


def _orientation_only(value: int) -> bytes:
    """向きだけを持つ、最小の EXIF(TIFF 形式)を作ります。"""
    return b"MM\x00\x2a\x00\x00\x00\x08" + struct.pack(">HHHIHHI", 1, 0x0112, 3, 1, value, 0, 0)


def _strip_jpeg(data: bytes) -> bytes:
    """JPEG から、APP0(JFIF)・APP2 の ICC・APP14(Adobe)以外の APP と、コメントを取り除きます。"""
    out, pos, orientation = bytearray(b"\xff\xd8"), 2, None
    while True:
        if data[pos] != 0xFF:
            raise ValueError("broken jpeg")
        while data[pos] == 0xFF:  # マーカーの前の詰め物を飛ばします
            pos += 1
        marker = data[pos]
        pos += 1
        if marker == 0xD9:
            raise ValueError("jpeg has no image data")
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        size = struct.unpack(">H", data[pos:pos + 2])[0]
        body = data[pos + 2:pos + size]
        if size < 2 or len(body) != size - 2:
            raise ValueError("broken jpeg")
        if marker == 0xE1 and body.startswith(b"Exif\x00\x00") and orientation is None:
            orientation = _orientation(body[6:])
        keep = (not 0xE0 <= marker <= 0xEF and marker != 0xFE) or marker in (0xE0, 0xEE) or (
            marker == 0xE2 and body.startswith(b"ICC_PROFILE\x00"))
        if marker == 0xE0 and not body.startswith(b"JFIF\x00"):
            keep = False  # JFXX(縮小画像)などは残しません
        if keep:
            out += b"\xff" + bytes([marker]) + data[pos:pos + size]
        pos += size
        if marker == 0xDA:  # ここから先は画像の本体です
            break
    end = data.rfind(b"\xff\xd9")
    if end < pos:
        raise ValueError("jpeg is truncated")
    if orientation is not None:
        exif = b"Exif\x00\x00" + _orientation_only(orientation)
        out[2:2] = b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif
    # 本体の後ろに付け足されたデータ(別の写真や動画が入ることがあります)は残しません
    return bytes(out) + _scan_only(data, pos)


def _scan_only(data: bytes, pos: int) -> bytes:
    """JPEG の画像の本体を、最初の終わりの印(EOI)まで取り出します。途中の APP とコメントは取り除きます。

    Args:
        data: ファイルの中身です。
        pos: 最初の走査データの始まりです。
    """
    out = bytearray()
    while True:
        nxt = data.find(b"\xff", pos)
        if nxt == -1:
            raise ValueError("jpeg is truncated")
        marker = data[nxt + 1]
        if marker == 0x00 or 0xD0 <= marker <= 0xD7:  # 走査データの一部です
            out += data[pos:nxt + 2]
            pos = nxt + 2
        elif marker == 0xFF:
            out += data[pos:nxt]
            pos = nxt + 1
        elif marker == 0xD9:
            return bytes(out + data[pos:nxt + 2])
        else:  # 段階的な JPEG では、走査の間に表などが入ります
            size = struct.unpack(">H", data[nxt + 2:nxt + 4])[0]
            out += data[pos:nxt]
            if not (0xE0 <= marker <= 0xEF or marker == 0xFE):
                out += data[nxt:nxt + 2 + size]
            pos = nxt + 2 + size


def _strip_png(data: bytes) -> bytes:
    """PNG から、表示に要らないチャンクを取り除きます。"""
    out, pos = bytearray(_PNG), len(_PNG)
    while True:
        size, name = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos:pos + 12 + size]
        if len(chunk) != 12 + size:
            raise ValueError("broken png")
        if name in _PNG_KEEP:
            out += chunk
        pos += 12 + size
        if name == b"IEND":
            return bytes(out)


def _strip_gif(data: bytes) -> bytes:
    """GIF から、コメントと、繰り返しの指定以外のアプリケーション拡張を取り除きます。"""
    def blocks_end(p: int) -> int:
        """長さつきの塊の並びの、終わりの次の位置を返します。"""
        while data[p]:
            p += data[p] + 1
        return p + 1

    pos = 13 + (3 << ((data[10] & 7) + 1) if data[10] & 0x80 else 0)
    out = bytearray(data[:pos])
    while True:
        kind = data[pos]
        if kind == 0x3B:
            return bytes(out + b"\x3b")
        if kind == 0x21:
            end = blocks_end(pos + 2)
            label = data[pos + 1]
            if label in (0xF9, 0x01) or (label == 0xFF and data[pos + 3:pos + 14] in (b"NETSCAPE2.0", b"ANIMEXTS1.0")):
                out += data[pos:end]
        elif kind == 0x2C:
            flags = data[pos + 9]
            end = blocks_end(pos + 10 + (3 << ((flags & 7) + 1) if flags & 0x80 else 0) + 1)
            out += data[pos:end]
        else:
            raise ValueError("broken gif")
        pos = end


def _strip_webp(data: bytes) -> bytes:
    """WebP から、EXIF と XMP を取り除きます。向きだけは残します。"""
    chunks: list[tuple[bytes, bytes]] = []
    pos, orientation = 12, None
    total = min(len(data), 8 + struct.unpack("<I", data[4:8])[0])
    while pos + 8 <= total:
        name, size = struct.unpack("<4sI", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + size]
        if len(body) != size:
            raise ValueError("broken webp")
        if name == b"EXIF":
            orientation = _orientation(body[6:] if body.startswith(b"Exif\x00\x00") else body)
        elif name in (b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF", b"ICCP"):
            chunks.append((name, body))
        pos += 8 + size + (size & 1)
    if not any(n in (b"VP8 ", b"VP8L", b"ANMF") for n, _ in chunks):
        raise ValueError("webp has no image data")
    out = bytearray()
    extended = chunks[0][0] == b"VP8X"
    if orientation is not None and extended:
        chunks.append((b"EXIF", _orientation_only(orientation)))
    for name, body in chunks:
        if name == b"VP8X":  # EXIF(0x08)と XMP(0x04)の有無の印を、中身に合わせます
            body = bytes([body[0] & ~0x0C | (0x08 if orientation is not None else 0)]) + body[1:]
        out += name + struct.pack("<I", len(body)) + body + (b"\x00" if len(body) & 1 else b"")
    return b"RIFF" + struct.pack("<I", len(out) + 4) + b"WEBP" + bytes(out)

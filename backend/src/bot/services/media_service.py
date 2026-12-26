"""添付ファイルの検証・付加情報の除去・一時保存です。

投稿者が分かる手がかりを残さないため、次のことをします。
    - 元のファイル名を捨て、`image_1.png` のような名前を付けます。元の名前は、DB・ログ・投稿に残しません。
    - 撮影場所・端末名・曲名・作者名などの付加情報を取り除きます。
種類は、Discord の申告やファイル名ではなく、ファイルの中身で判定します。
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import MIB, Config
from ..utils import image_metadata
from .av_tool import AvTool, ToolMissing

log = logging.getLogger(__name__)

# 受け付ける拡張子です。ここで大まかに断り、最後は中身で判定します。
ALLOWED_EXT = {
    "image": {"png", "jpg", "jpeg", "gif", "webp"},
    "audio": {"mp3", "wav", "ogg", "m4a", "flac", "aac", "opus"},
    "video": {"mp4", "mov", "webm", "mkv", "m4v"},
}
_CONTENT_TYPE = {
    "png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
    "mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg", "opus": "audio/ogg", "m4a": "audio/mp4",
    "flac": "audio/flac", "aac": "audio/aac",
    "mp4": "video/mp4", "m4v": "video/mp4", "mov": "video/quicktime", "webm": "video/webm", "mkv": "video/x-matroska",
}
BROKEN_TEXT = "❌ ファイルを読み取れませんでした。壊れているか、対応していない形式の可能性があります。"
TOOL_MISSING_TEXT = "❌ この Bot には音声・動画を扱う部品（ffmpeg）が入っていません。管理者にお知らせください。"


@dataclass
class PreparedMedia:
    """投稿へ添付する、処理済みのファイルです。filename は Bot が付けた名前です。"""

    path: str
    filename: str
    content_type: str
    kind: str
    size: int


def extension_of(filename: str) -> str:
    """ファイル名から拡張子を取り出します(小文字)。なければ空文字です。"""
    return filename.rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""


class MediaService:
    """添付の検証・処理・掃除を受け持ちます。"""

    def __init__(self, config: Config, av: AvTool | None = None):
        """依存を受け取ります。

        Args:
            config: 設定です(上限・一時保存先)。
            av: 音声・動画を扱う部品です(省略時は既定のものを使います)。
        """
        self.config, self.av = config, av or AvTool()

    def validate(self, attachments: list[Any]) -> list[str]:
        """ダウンロードの前に、個数・大きさ・拡張子を確かめます。

        Args:
            attachments: filename / size を持つ添付です。

        Returns:
            問題の説明です(空なら問題ありません)。元のファイル名は本人にだけ見せる文にも書かず、順番で示します。
        """
        if not attachments:
            return ["ファイルが添付されていません。"]
        errors: list[str] = []
        if len(attachments) > self.config.media_max_files:
            errors.append(f"添付は最大 {self.config.media_max_files} 個までです。")
        for i, a in enumerate(attachments[: self.config.media_max_files], start=1):
            if not any(extension_of(a.filename) in exts for exts in ALLOWED_EXT.values()):
                errors.append(f"{i}個目: 対応していない形式です（画像 png・jpg・gif・webp / 音声 mp3・m4a・wav・ogg・opus・flac・aac / "
                              "動画 mp4・mov・webm・mkv・m4v）。")
            elif a.size > self.config.media_max_bytes:
                errors.append(f"{i}個目: 1個の上限 {self.config.media_max_bytes // MIB}MiB を超えています。")
        if not errors and sum(a.size for a in attachments) > self.config.media_max_total_bytes:
            errors.append(f"合計の上限 {self.config.media_max_total_bytes // MIB}MiB を超えています。")
        return errors

    async def save(self, attachment: Any, folder: str, index: int) -> PreparedMedia:
        """添付を保存し、付加情報を取り除いて、投稿できる形にします。

        Args:
            attachment: save() / filename / size を持つ添付です。
            folder: 一時フォルダの名前です(投稿ごとに別のものを使います)。
            index: 投稿の中での順番(0から)です。

        Returns:
            処理済みのファイルです。

        Raises:
            ValueError: 中身を読めない、または対応していないときです。
            ToolMissing: 音声・動画を扱う部品がないときです。
        """
        dest_dir = self.config.media_tmp_dir / folder
        dest_dir.mkdir(parents=True, exist_ok=True)
        raw = dest_dir / f"raw_{index}"  # 元のファイル名は、一時ファイルの名前にも使いません
        await attachment.save(raw)
        try:
            head = await asyncio.to_thread(self._head, raw)
            if image_metadata.sniff(head) is not None:
                kind, ext = "image", image_metadata.sniff(head)
                dest = dest_dir / f"{index}.{ext}"
                await asyncio.to_thread(self._strip_image, raw, dest)
            else:
                info = await self.av.probe(raw, extension_of(attachment.filename))
                kind, ext = info.kind, info.ext
                dest = dest_dir / f"{index}.{ext}"
                await self.av.strip(raw, dest, kind)
        finally:
            raw.unlink(missing_ok=True)
        return PreparedMedia(str(dest), f"{kind}_{index + 1}.{ext}", _CONTENT_TYPE[ext], kind, dest.stat().st_size)

    async def prepare(self, attachments: list[Any]) -> tuple[str, list[PreparedMedia]]:
        """添付をまとめて処理します。

        Args:
            attachments: validate() を通った添付です。

        Returns:
            (一時フォルダの名前, 処理済みのファイル)です。使い終えたら cleanup() を呼びます。
            途中で失敗したときは、フォルダを消してから例外を出します。
        """
        folder = uuid.uuid4().hex
        try:
            return folder, [await self.save(a, folder, i) for i, a in enumerate(attachments)]
        except BaseException:
            self.cleanup(folder)
            raise

    @staticmethod
    def _head(path: Path, size: int = 16) -> bytes:
        """ファイルの先頭を読みます(別のスレッドで呼びます)。"""
        with open(path, "rb") as f:
            return f.read(size)

    @staticmethod
    def _strip_image(src: Path, dest: Path) -> None:
        """画像の付加情報を取り除いて書き出します(別のスレッドで呼びます)。"""
        dest.write_bytes(image_metadata.strip(src.read_bytes()))

    def cleanup(self, folder: str) -> None:
        """一時フォルダを消します。"""
        shutil.rmtree(self.config.media_tmp_dir / folder, ignore_errors=True)

    def cleanup_all(self) -> int:
        """残っている一時フォルダをすべて消します(起動時に呼びます)。消した個数を返します。"""
        root = self.config.media_tmp_dir
        folders = [p for p in root.iterdir() if p.is_dir()] if root.exists() else []
        for p in folders:
            shutil.rmtree(p, ignore_errors=True)
        return len(folders)


def media_error_text(error: Exception) -> str:
    """添付の処理で起きた例外を、本人に見せる文にします。"""
    return TOOL_MISSING_TEXT if isinstance(error, ToolMissing) else BROKEN_TEXT

"""ffprobe と ffmpeg を呼び出して、音声・動画の種類を調べ、付加情報を取り除きます。

再圧縮はしません(中の音声・映像は、そのまま写します)。利用者が送ったファイルを扱うため、読み込める形式と
通信の方法を限り、時間の上限を付けます。
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 60
# 読み込みを許す形式です。再生リストなど、別のファイルや通信先を読みに行く形式は含めません。
_INPUT = ("-protocol_whitelist", "file", "-format_whitelist",
          "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,wav,ogg,flac,aac")
_MOV_EXT = {"video": ("mp4", "mov", "m4v"), "audio": ("m4a",)}


class ToolMissing(Exception):
    """ffmpeg・ffprobe が見つからないときの例外です。"""


@dataclass(frozen=True)
class AvInfo:
    """調べた結果です。kind は 'audio' か 'video'、ext は中身に合った拡張子です。"""

    kind: str
    ext: str


class AvTool:
    """音声・動画の判定と、付加情報の除去を受け持ちます。"""

    def __init__(self, timeout: float = TIMEOUT_SECONDS) -> None:
        """初期化します。

        Args:
            timeout: 1回の呼び出しの上限(秒)です。
        """
        self.timeout = timeout

    @staticmethod
    def available() -> bool:
        """ffmpeg と ffprobe が使えるかを返します。"""
        return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None

    async def _run(self, *args: str) -> bytes:
        """コマンドを実行し、標準出力を返します。

        Raises:
            ToolMissing: コマンドがないときです。
            ValueError: 失敗したとき、または時間切れのときです(中身が壊れているとみなします)。
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
        except FileNotFoundError as e:
            raise ToolMissing(args[0]) from e
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), self.timeout)
        except (TimeoutError, asyncio.CancelledError) as e:
            proc.kill()
            await proc.wait()
            if isinstance(e, asyncio.CancelledError):
                raise
            raise ValueError("media tool timed out") from e
        if proc.returncode != 0:
            raise ValueError("media tool failed")
        return out

    async def probe(self, path: Path, declared_ext: str) -> AvInfo:
        """ファイルの中身から、種類と拡張子を決めます。

        Args:
            path: 調べるファイルです。
            declared_ext: 送られてきたファイル名の拡張子です(中身と矛盾しないときだけ使います)。

        Returns:
            種類と拡張子です。

        Raises:
            ValueError: 音声・動画として読めないときです。
        """
        out = await self._run("ffprobe", "-v", "error", *_INPUT, "-show_entries",
                              "format=format_name:stream=codec_type,codec_name:stream_disposition=attached_pic",
                              "-of", "json", f"file:{path}")
        info = json.loads(out or b"{}")
        streams = info.get("streams", [])
        # 音楽ファイルのジャケット画像は、映像として数えません
        video = [s for s in streams if s.get("codec_type") == "video"
                 and not s.get("disposition", {}).get("attached_pic")]
        audio = [s for s in streams if s.get("codec_type") == "audio"]
        if not video and not audio:
            raise ValueError("no audio or video")
        kind = "video" if video else "audio"
        fmt = info.get("format", {}).get("format_name", "")
        codecs = {s.get("codec_name") for s in video[:1] + audio[:1]}
        return AvInfo(kind, self._extension(fmt, kind, codecs, declared_ext))

    @staticmethod
    def _extension(fmt: str, kind: str, codecs: set[str | None], declared: str) -> str:
        """形式の名前から、書き出しに使う拡張子を決めます。"""
        if fmt.startswith("mov"):
            names = _MOV_EXT[kind]
            return declared if declared in names else names[0]
        if fmt.startswith("matroska"):
            web = codecs <= {"vp8", "vp9", "av1", "opus", "vorbis"}
            return "webm" if web and declared != "mkv" else "mkv"
        if fmt == "ogg":
            return "opus" if declared == "opus" else "ogg"
        if fmt in ("mp3", "wav", "flac", "aac"):
            return fmt
        raise ValueError("unsupported format")

    async def strip(self, src: Path, dest: Path, kind: str) -> None:
        """曲名・作者・撮影場所・章・ジャケット画像などを取り除いて書き出します。

        Args:
            src: 元のファイルです。
            dest: 書き出し先です(拡張子で形式が決まります)。
            kind: 'audio' か 'video' です。

        Raises:
            ValueError: 書き出せないときです。
        """
        maps = ("-map", "0:a:0") if kind == "audio" else ("-map", "0:V:0", "-map", "0:a:0?")
        extra = ("-movflags", "+faststart") if dest.suffix in (".mp4", ".m4a", ".m4v", ".mov") else ()
        await self._run("ffmpeg", "-v", "error", "-nostdin", "-y", *_INPUT, "-i", f"file:{src}", *maps,
                        "-c", "copy", "-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1",
                        "-fflags", "+bitexact", "-threads", "1", *extra, f"file:{dest}")

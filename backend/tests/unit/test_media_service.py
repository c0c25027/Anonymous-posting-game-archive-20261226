"""添付の検証・処理。元のファイル名と付加情報を残さず、12形式の音声・動画と4形式の画像を受け付ける。"""
import asyncio
import json
import logging

import pytest

from bot.services.av_tool import AvTool, ToolMissing
from bot.services.media_service import media_error_text
from bot.ui.views import MediaModal
from bot.utils.logging_setup import JsonFormatter, quiet_noisy_loggers
from tests.interactions import UiInteraction
from tests.media_files import AUDIO, HAS_FFMPEG, SECRETS, VIDEO, attachment, image_bytes, make_av, probe

NAME = "yamada_taro_2026"
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg がありません")


async def submit(world, files, text="", uid=10):
    modal = MediaModal(world)
    modal.files._values, modal.content._value, modal.reply_id._value = files, text, ""
    ia = UiInteraction(uid)
    await modal.on_submit(ia)
    assert ia.all_private()
    return ia


def last_post(world):
    return list(world.fake.post.messages.values())[-1]


@pytest.mark.parametrize("fmt,ext", [("JPEG", "jpg"), ("PNG", "png"), ("GIF", "gif"), ("WEBP", "webp")])
async def test_image_is_posted_with_a_neutral_name(world, fmt, ext):
    ia = await submit(world, [attachment(image_bytes(fmt), f"{NAME}.{ext}")], "こんにちは")
    assert "完了しました" in ia.text
    msg = last_post(world)
    assert [a.filename for a in msg.attachments] == [f"image_1.{ext}"]
    assert msg.embeds[0].image.url == f"attachment://image_1.{ext}" and msg.embeds[0].description == "こんにちは"


@needs_ffmpeg
@pytest.mark.parametrize("ext", AUDIO + VIDEO)
async def test_every_audio_and_video_format_is_playable_and_clean(world, tmp_path, ext):
    data = make_av(tmp_path, ext)
    (tmp_path / f"x.{ext}").write_bytes(data)
    media = world.media
    folder, [pm] = await media.prepare([attachment(data, f"{NAME}.{ext}", content_type=None)])
    out = open(pm.path, "rb").read()
    assert not any(s in out for s in SECRETS)
    kind = "audio" if ext in AUDIO else "video"
    assert (pm.kind, pm.filename) == (kind, f"{kind}_1.{ext}") and pm.size == len(out)
    before, after = probe(str(tmp_path / f"x.{ext}")).split(), probe(pm.path).split()
    assert after[:1] == before[:1] and (len(after) == len(before) or ext == "mp3")   # 形式は同じ(mp3 はジャケット画像が消える)
    assert abs(float(after[-1]) - 1.0) < 0.2                                          # 長さも同じ
    media.cleanup(folder)
    assert not (world.config.media_tmp_dir / folder).exists()


@needs_ffmpeg
async def test_mixed_files_keep_their_order(world, tmp_path):
    files = [attachment(make_av(tmp_path, "mp4"), "同じ名前.mp4"), attachment(image_bytes("PNG"), "同じ名前.png"),
             attachment(make_av(tmp_path, "mp3"), "同じ名前.mp3")]
    assert "完了しました" in (await submit(world, files)).text
    assert [a.filename for a in last_post(world).attachments] == ["video_1.mp4", "image_2.png", "audio_3.mp3"]
    assert last_post(world).embeds[0].description == "メディア投稿"


@needs_ffmpeg
async def test_type_is_decided_by_content(world, tmp_path):
    folder, [pm] = await world.media.prepare([attachment(make_av(tmp_path, "webm"), "x.mp4")])
    assert pm.filename == "video_1.webm"                                              # 名前と中身が違えば、中身に合わせる
    _, [pm] = await world.media.prepare([attachment(image_bytes("PNG"), "x.jpg")])
    assert pm.filename == "image_1.png"


@needs_ffmpeg
@pytest.mark.parametrize("data", [
    b"hello", b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n",
    b"ffconcat version 1.0\nfile '/etc/passwd'\n"])
async def test_fake_video_and_playlists_are_refused(world, data):
    ia = await submit(world, [attachment(data, "x.mp4", "video/mp4")], "本文")
    assert "読み取れませんでした" in ia.text and world.fake.post.messages == {}
    assert list(world.config.media_tmp_dir.iterdir()) == []                           # 一時ファイルを残さない


async def test_limits(world):
    ok = attachment(b"", "a.png")
    validate = world.media.validate
    assert validate([ok]) == [] and validate([]) != []
    ok.size = world.config.media_max_bytes
    assert ok.size == 20 * 1024 * 1024 and validate([ok, ok]) == []
    assert "合計" in validate([ok, ok, attachment(b"1", "b.png")])[0]
    ok.size += 1
    assert "1個目" in validate([ok])[0] and "20MiB" in validate([ok])[0]
    assert "最大 4 個" in validate([attachment(b"", "a.png")] * 5)[0]
    assert "対応していない" in validate([attachment(b"", f"{NAME}.exe")])[0]
    assert NAME not in validate([attachment(b"", f"{NAME}.exe")])[0]


async def test_original_name_is_not_left_anywhere(world, caplog):
    quiet_noisy_loggers()
    with caplog.at_level(logging.DEBUG):
        await submit(world, [attachment(image_bytes("JPEG"), f"{NAME}.jpg")])
        await submit(world, [attachment(b"\xff\xd8\xff broken", f"{NAME}.jpg")])
    out = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    for t in await world.db.fetchall("SELECT name FROM sqlite_master WHERE type='table'"):
        out += json.dumps([tuple(r) for r in await world.db.fetchall(f"SELECT * FROM {t['name']}")], default=str)
    assert NAME not in out and "image_1.jpg" in out


async def test_missing_ffmpeg_is_explained(world, monkeypatch):
    async def missing(*a, **k):
        raise FileNotFoundError
    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing)
    ia = await submit(world, [attachment(b"RIFF0000WAVE", "a.wav")])
    assert "ffmpeg" in ia.text and "ffmpeg" in media_error_text(ToolMissing("ffmpeg"))


async def test_slow_tool_is_stopped():
    with pytest.raises(ValueError):
        await AvTool(timeout=0.2)._run("sleep", "5")


async def test_discord_refusing_the_size_is_explained(world):
    error = RuntimeError("x")
    error.status = 413
    world.fake.post.fail_send = error
    ia = await submit(world, [attachment(image_bytes("PNG"), "a.png")], "本文")
    assert "大きすぎて" in ia.text and "本文" in ia.text and await world.repos.posts.count() == 0


async def test_stopped_person_is_refused_before_processing(world):
    pid = (await world.post.create(10, "x")).post_id
    await world.restrictions.stop(1, str(pid), 24, "理由")

    async def never(*a):
        raise AssertionError("処理してはいけません")
    world.media.prepare = never
    assert "止められています" in (await submit(world, [attachment(b"", "a.png")])).text


async def test_leftover_files_are_removed_at_startup(world):
    (world.config.media_tmp_dir / "old").mkdir(parents=True)
    assert world.media.cleanup_all() == 1 and world.media.cleanup_all() == 0

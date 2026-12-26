"""Discord を使わずにサービスを検証するための最小限のフェイク。"""
from __future__ import annotations

import datetime
import types

import discord


def not_found():
    """discord.NotFound を作る。"""
    return discord.NotFound(types.SimpleNamespace(status=404, reason="nf"), "not found")


class FakeUser:
    """DM 送信の成否を切り替えられるユーザー。"""

    def __init__(self, uid: int, fail: Exception | None = None):
        self.id = uid
        self.mention = f"<@{uid}>"
        self.fail = fail
        self.dms: list[str] = []
        self.files: list[tuple[str, bytes]] = []  # 添付ファイル（名前, 内容）
        self.sent_kw: list[dict] = []             # send() に渡したキーワード引数（view・allowed_mentions など）

    async def send(self, content: str = "", **kw):
        if self.fail:
            raise self.fail
        self.dms.append(content)
        self.sent_kw.append(kw)
        f = kw.get("file")
        if f is not None:
            self.files.append((f.filename, f.fp.read()))


class FakeMessage:
    """送信・編集・リアクション・削除を記録するメッセージ。"""

    def __init__(self, channel: "FakeChannel", mid: int, kwargs: dict):
        self.channel, self.id, self.kwargs = channel, mid, kwargs
        self.embeds = [kwargs["embed"]] if "embed" in kwargs else []
        self.view = kwargs.get("view")
        self.reactions: list = []
        self.edits: list[dict] = []
        self.added: list[str] = []
        self.deleted = False
        self.attachments = [types.SimpleNamespace(id=mid * 10 + i, filename=f.filename)
                            for i, f in enumerate(kwargs.get("files", []))]
        self.jump_url = f"https://discord.com/channels/1/{channel.id}/{mid}"
        self.fail_reaction = False
        self.author = types.SimpleNamespace(id=1)          # Bot 自身（FakeClient.user.id と同じ）
        self.created_at = datetime.datetime.now(datetime.timezone.utc)

    async def edit(self, **kw):
        self.edits.append(kw)
        if "embed" in kw:
            self.embeds = [kw["embed"]]
        if "view" in kw:
            self.view = kw["view"]

    async def add_reaction(self, emoji):
        if self.fail_reaction:
            raise discord.HTTPException(types.SimpleNamespace(status=500, reason="x"), "x")
        self.added.append(emoji)

    async def delete(self):
        self.deleted = True
        self.channel.messages.pop(self.id, None)

    async def reply(self, **kw):
        return await self.channel.send(reference=self, **kw)


class FakeChannel:
    """メッセージを保持するチャンネル。fail_send で送信失敗を再現する。"""

    def __init__(self, cid: int):
        self.id = cid
        self.messages: dict[int, FakeMessage] = {}
        self.sent: list[dict] = []
        self._next = 9000
        self.fail_send: Exception | None = None
        self.guild = types.SimpleNamespace(id=555, me=object())
        self.perms = {"view_channel": True, "read_message_history": True}

    def permissions_for(self, member):
        """Bot の権限（テストでは perms で切り替える）。"""
        return types.SimpleNamespace(**self.perms)

    async def send(self, **kw):
        if self.fail_send:
            raise self.fail_send
        self._next += 1
        reference = kw.pop("reference", None)
        m = FakeMessage(self, self._next, kw)
        # 実際の discord.Message.reference は MessageReference で、返信先は message_id で表す
        m.reference = types.SimpleNamespace(message_id=reference.id) if reference is not None else None
        self.messages[m.id] = m
        self.sent.append(kw)
        return m

    async def fetch_message(self, mid: int):
        if mid not in self.messages:
            raise not_found()
        return self.messages[mid]

    async def history(self, limit=100):
        for m in reversed(list(self.messages.values())[-limit:]):  # Discord は新しい順
            yield m


class FakeClient:
    """get_channel / fetch_channel / fetch_user / user を提供するクライアント。"""

    def __init__(self, post_id=100, reveal_id=200):
        self.post, self.reveal = FakeChannel(post_id), FakeChannel(reveal_id)
        self.channels = {post_id: self.post, reveal_id: self.reveal}
        self.users: dict[int, FakeUser] = {}
        self.user = types.SimpleNamespace(id=1)

    def get_channel(self, cid):
        return self.channels.get(cid)

    async def fetch_channel(self, cid):
        if cid not in self.channels:
            raise not_found()
        return self.channels[cid]

    async def fetch_user(self, uid):
        return self.users.setdefault(uid, FakeUser(uid))

"""画面(ボタン・入力画面・本人にだけ見える返信)を、Discord なしで動かすためのフェイクです。"""
from __future__ import annotations

import types


class UiInteraction:
    """応答・追加の返信・入力画面・画面の書き換えを記録するインタラクションです。

    Attributes:
        messages: send_message / followup.send の内容です(content と引数の組)。
        modal: 開いた入力画面です。
        edits: 画面の書き換えの内容です。
    """

    def __init__(self, user_id: int, guild_id: int = 555, app=None):
        """操作する人と、サーバーを指定します。"""
        self.user = types.SimpleNamespace(id=user_id)
        self.guild_id, self.client = guild_id, types.SimpleNamespace(app=app)
        self.messages: list[tuple[str | None, dict]] = []
        self.modal = None
        self.edits: list[dict] = []
        self.deferred: dict | None = None
        self._done = False
        self.response = types.SimpleNamespace(
            is_done=lambda: self._done, send_message=self._respond, send_modal=self._modal,
            defer=self._defer, edit_message=self._edit)
        self.followup = types.SimpleNamespace(send=self._follow)

    def _once(self) -> None:
        """Discord と同じく、最初の応答は1回だけにします。"""
        assert not self._done, "最初の応答を2回しています"
        self._done = True

    async def _respond(self, content=None, **kw):
        self._once()
        self.messages.append((content, kw))

    async def _modal(self, modal):
        self._once()
        self.modal = modal

    async def _defer(self, **kw):
        self._once()
        self.deferred = kw

    async def _edit(self, **kw):
        self._once()
        self.edits.append(kw)

    async def _follow(self, content=None, **kw):
        assert self._done, "最初の応答の前に、追加の返信をしています"
        self.messages.append((content, kw))

    async def edit_original_response(self, **kw):
        """最初に出した画面を書き換えます。"""
        self.edits.append(kw)

    @property
    def text(self) -> str:
        """返信の文と埋め込み表示を、まとめて文字列にします。"""
        parts = []
        for content, kw in self.messages + [(e.get("content"), e) for e in self.edits]:
            parts.append(content or "")
            embeds = list(kw.get("embeds") or []) + ([kw["embed"]] if kw.get("embed") else [])
            parts += [repr(e.to_dict()) for e in embeds]
        return "\n".join(parts)

    def all_private(self) -> bool:
        """返信がすべて、本人にだけ見えるものかを返します。"""
        return all(kw.get("ephemeral") for _, kw in self.messages)


def button(view, label: str):
    """ビューから、文の一部でボタンを探します。"""
    return next(i for i in view.children if label in (getattr(i, "label", "") or ""))

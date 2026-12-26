"""App の組み立て（旧DB上での起動）と、コマンド共通ガード（Guild・権限）。"""
import types


from bot.ui.views import AnonModal


class FakeInteraction:
    def __init__(self, user_id, guild_id):
        self.user = types.SimpleNamespace(id=user_id)
        self.guild_id = guild_id
        self.sent = []
        outer = self

        class Resp:
            def __init__(self):
                self._done = False

            def is_done(self):
                return self._done

            async def send_message(self, content=None, **kw):
                self._done = True
                outer.sent.append(content)

            async def defer(self, **kw):
                self._done = True

        class Follow:
            async def send(self, content=None, **kw):
                outer.sent.append(content)

        self.response, self.followup = Resp(), Follow()


async def test_guard_denies_other_guild_and_non_admin_and_audits(world):
    other = FakeInteraction(1, guild_id=999)
    assert not await world.guard(other, "admin", "x")
    assert "利用できません" in other.sent[0]
    nobody = FakeInteraction(12345, guild_id=555)
    assert not await world.guard(nobody, "admin", "setup_anon")
    assert "権限" in nobody.sent[0]
    owner = FakeInteraction(1, guild_id=555)
    assert await world.guard(owner, "owner", "x") and await world.guard(owner, None, "x")
    audit = await world.repos.audit.recent()
    assert sum(1 for r in audit if r["result"] == "denied") >= 2


async def test_guard_denies_everything_when_guild_cannot_be_resolved(world):
    world.allowed_guild_id = None
    world.config = type(world.config)(**{**world.config.__dict__, "guild_id": None})
    world.fake.post.guild = None                        # 投稿チャンネルの Guild も解決できない状態
    ia = FakeInteraction(1, guild_id=555)
    assert not await world.guard(ia, None, "x")                       # 解決できない場合は拒否（fail closed）


async def test_guild_resolved_from_post_channel(world):
    world.allowed_guild_id = None
    world.fake.post.guild = types.SimpleNamespace(id=777)
    assert await world.resolve_guild() == 777


async def test_anon_modal_posts_and_replies_with_v1_text(world):
    modal = AnonModal(world)
    modal.content._value = "こんにちは"
    modal.reply_id._value = ""
    ia = FakeInteraction(10, guild_id=555)
    await modal.on_submit(ia)
    assert ia.sent == ["✅ No.0850 投稿が完了しました。"]
    world.fake.post.fail_send = RuntimeError("x")
    ia2 = FakeInteraction(10, guild_id=555)
    await modal.on_submit(ia2)
    assert ia2.sent[0].startswith("❌ エラーが発生し、投稿できませんでした。")
    assert "こんにちは" in ia2.sent[0]                                # 書いた文を本人に返し、書き直しを防ぐ

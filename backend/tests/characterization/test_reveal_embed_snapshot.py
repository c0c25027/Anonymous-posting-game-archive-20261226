"""開示メッセージ（週次・リアクション）の現行の出力を、完全一致で固定する特性化テスト。

週次開示のメッセージに本文を載せる変更（機能1-b）の前に作成した。変更後も、
リアクション開示の出力は、このテストの期待値のまま変わらない。
週次開示だけは、本文の追加に合わせて、このテストの期待値を更新する。
"""
import discord

POST_URL = "https://discord.com/channels/1/100/{mid}"


def fields(post_id, mid, author=42):
    """3つのフィールド（投稿 No・投稿者・元の投稿）の期待値。"""
    return [
        {"name": "投稿 No", "value": f"{post_id:04}", "inline": True},
        {"name": "投稿者", "value": f"<@{author}>", "inline": True},
        {"name": "元の投稿", "value": f"[リンク]({POST_URL.format(mid=mid)})", "inline": True},
    ]


async def reveal_and_capture(world, method, text="こんにちは"):
    """投稿を作って開示し、開示チャンネルへ送られた Embed の辞書と、投稿の番号・メッセージIDを返す。"""
    res = await world.post.create(42, text, anon_name="猫")
    assert res.ok
    mid = int((await world.repos.posts.get(res.post_id))["message_id"])
    out = await world.reveal.reveal(res.post_id, method)
    assert out.status == "revealed"
    sent = world.fake.reveal.sent
    assert len(sent) == 1 and set(sent[0]) == {"embed"}          # 送るのは Embed だけ（本文テキストなし）
    return res.post_id, mid, sent[0]["embed"].to_dict()


async def test_weekly_reveal_embed_is_exactly_this(world):
    """意図した変更（機能1-b）: 週次開示だけ、説明に本文が加わる。"""
    pid, mid, d = await reveal_and_capture(world, "weekly")
    assert d == {"type": "rich", "title": "📅 週次強制開示", "color": discord.Color.orange().value,
                 "flags": 0, "description": "こんにちは", "fields": fields(pid, mid)}


async def test_reaction_reveal_embed_is_exactly_this(world):
    pid, mid, d = await reveal_and_capture(world, "reaction")
    assert d == {"type": "rich", "title": "🔍 開示請求！", "color": discord.Color.red().value,
                 "flags": 0, "fields": fields(pid, mid)}


async def test_only_the_weekly_reveal_embed_contains_the_body(world):
    """本文を載せるのは週次だけ。リアクション開示は、従来どおり本文を載せない。"""
    for method in ("weekly", "reaction"):
        world.fake.reveal.sent.clear()
        _, _, d = await reveal_and_capture(world, method, text=f"本文-{method}")
        if method == "weekly":
            assert d["description"] == "本文-weekly"
        else:
            assert "description" not in d and f"本文-{method}" not in repr(d)
        await world.db.execute("DELETE FROM posts")                 # 次の方式のために初期化
        await world.db.execute("DELETE FROM sqlite_sequence WHERE name='posts'")

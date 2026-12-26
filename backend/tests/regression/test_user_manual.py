"""ユーザーマニュアル。本人にだけ見せる要点・全文・FAQ・公開ページへのリンクを確かめる。"""
from dataclasses import replace

import discord
from bot.services.manual_service import UNAVAILABLE
from bot.ui.views import PostButtonView, SupportAskButton
from tests.interactions import UiInteraction

UID = 4100
URL = "https://example.com/manual/"


async def press(world, uid=UID, guild_id=555):
    ia = UiInteraction(uid, guild_id)
    await PostButtonView(world).manual_button.callback(ia)
    return ia


def use_url(world, url=URL):
    world.config = world.manual.config = replace(world.config, manual_url=url)


async def test_manual_is_shown_only_to_the_person_without_dm(world):
    ia = await press(world)
    assert ia.deferred == {"ephemeral": True} and ia.all_private() and world.fake.users == {}
    assert all(len(text) <= 2000 for text, _ in ia.messages)
    assert all(isinstance(kw["allowed_mentions"], discord.AllowedMentions) for _, kw in ia.messages)
    assert all("view" not in kw for _, kw in ia.messages[:-1])
    assert isinstance(ia.messages[-1][1]["view"].children[-1], SupportAskButton)


async def test_without_url_the_full_text_is_shown_in_discord(world):
    text = (await press(world)).text
    assert "使い方の要点" in text and "投稿するまでの手順" in text and "{{" not in text


async def test_with_url_only_the_key_points_and_a_link_are_shown(world):
    use_url(world)
    ia = await press(world)
    assert "完全な匿名ではありません" in ia.text and "9個" in ia.text          # 重要な注意は、リンクを開かなくても読める
    assert "投稿するまでの手順" not in ia.text
    assert ia.messages[-1][1]["view"].children[0].url == URL


async def test_current_settings_are_filled_in_and_follow_changes(world):
    await world.repos.settings.set("reaction_threshold", "5")
    await world.repos.settings.set_weekly(True, 2, 5, 20, 30)
    for text in (await world.manual.summary(), await world.manual.full()):
        assert "5個" in text and "毎週土曜日 20:30（日本時間）に2件" in text


async def test_faq_is_always_shown_in_discord(world):
    use_url(world)
    assert "よくある質問" not in (await press(world)).text
    fid = await world.repos.support.add_faq("開示はいつ？", "リアクションが集まったときです。")
    assert "**Q. 開示はいつ？**\nA. リアクションが集まったときです。" in (await press(world)).text
    assert await world.repos.support.remove_faq(fid)
    assert "開示はいつ？" not in (await press(world)).text


async def test_long_faq_is_split_into_pages_within_limit(world):
    for i in range(30):
        await world.repos.support.add_faq(f"質問{i}", "答え" * 200)
    pages = await world.manual.pages()
    assert len(pages) > 3 and all(len(p) <= 1900 for p in pages) and "質問29" in "\n".join(pages)


async def test_missing_file_still_shows_the_key_points(world):
    world.manual.config = replace(world.config, manual_file=world.config.data_dir / "none.md")
    text = (await press(world)).text
    assert UNAVAILABLE in text and "完全な匿名ではありません" in text


async def test_other_guild_is_denied(world):
    assert "利用できません" in (await press(world, guild_id=999)).text


async def test_manual_states_the_anonymity_facts_and_nothing_about_external_services(world):
    text = await world.manual.full()
    for phrase in ("投稿者の Discord ID", "データベースに保存しません", "データベースを開くと", "90日", "週次の投稿一覧",
                   "投稿したときの条件", "開示の表示も消えます", "質問した人の名前は管理者に伝わりません", "/my_data"):
        assert phrase in text, phrase
    for gone in ("強制開示", "AI", "外部のサービス"):
        assert gone not in text, gone


async def test_answer_that_could_not_be_sent_by_dm_is_shown_here_once(world):
    no = await world.repos.support.create(UID, "質問です")
    await world.repos.support.claim_answer(no, "答えです", "private", None)
    assert "答えです" not in (await press(world, uid=UID + 1)).text                # ほかの人には見せない
    assert "答えです" in (await press(world)).text
    assert (await world.repos.support.get(no))["asker_id"] is None                 # 届いたら ID を消す
    assert "答えです" not in (await press(world)).text


async def test_no_message_ends_with_a_lone_heading(world):
    """規約とマニュアルを Discord の中で分けて出すとき、どの塊も見出しで終わらない。"""
    pages = [*world.manual.terms_pages(), *await world.manual.pages()]
    assert len(pages) >= 4
    for page in pages:
        assert len(page) <= 1900 and not page.splitlines()[-1].startswith("#"), page[-60:]

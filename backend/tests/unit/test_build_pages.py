"""公開ページの生成。文書の正本から作り、設定値・外部の読み込み・壊れたリンクを載せない。"""
import importlib.util
import re
import sys

import pytest

from bot.config import Config
from tests.conftest import ROOT

pytest.importorskip("markdown_it")
spec = importlib.util.spec_from_file_location("build_pages", ROOT.parent / "scripts" / "build_pages.py")
pages = importlib.util.module_from_spec(spec)
sys.modules["build_pages"] = pages
spec.loader.exec_module(pages)


@pytest.fixture(scope="module")
def files():
    return pages.SiteBuilder("https://github.com/example/repo").build()


def test_all_pages_are_built_and_pass_the_checks(files):
    assert {"index.html", "site.css", "favicon.svg", *(p.output for p in pages.PAGES)} <= set(files)
    assert pages.check(files) == []


def test_user_page_uses_the_same_text_as_discord(files):
    source = (ROOT.parent / "docs" / "user-manual.md").read_text(encoding="utf-8")
    plain = re.sub(r"<[^>]+>", "", files["user.html"])
    headings = re.findall(r"^#+ (.+)$", source, re.M)
    assert len(headings) > 10
    for line in headings:
        assert line in plain, line


def test_terms_page_has_the_whole_text_and_the_version(files):
    """Discord で案内する規約と、公開ページの規約を、同じ文にする。"""
    source = (ROOT.parent / "docs" / "terms.md").read_text(encoding="utf-8")
    plain = re.sub(r"<[^>]+>", "", files["terms.html"])
    lines = re.findall(r"^(?:#+|-|版:| *\d+\.) (.+)$", source, re.M)
    assert len(lines) > 90
    for line in lines:
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line).replace("**", "").replace("`", "")
        assert text in plain, text


def test_terms_are_numbered_articles_in_order(files):
    """規約は、第1条から順に番号の付いた条文にする。目次の番号を、二重に付けない。"""
    titles = re.findall(r"<h2[^>]*>(第(\d+)条（[^）]+）)</h2>", files["terms.html"])
    assert [int(n) for _, n in titles] == list(range(1, len(titles) + 1)) and len(titles) >= 15
    assert '<ol class="toc--articles">' in files["terms.html"] and '<ol class="toc--articles">' not in files["user.html"]


def test_references_to_articles_point_to_the_right_article():
    """ほかの文書や条文から「第N条」と書いた先が、その内容の条文であること。"""
    docs = ROOT.parent / "docs"
    terms = (docs / "terms.md").read_text(encoding="utf-8")
    for number, title in (("5", "匿名性の範囲"), ("6", "投稿者の開示"), ("8", "禁止事項")):
        assert f"## 第{number}条（{title}）" in terms
    assert "[利用規約](terms.md)の第5条" in (docs / "privacy-policy.md").read_text(encoding="utf-8")


def test_each_page_has_one_key_point_and_numbered_figures(files):
    """結論の箱は1ページに1つまで。図と表の番号は、ページごとに1から順に付ける。"""
    for page in pages.PAGES:
        assert files[page.output].count('class="keypoint"') == 1, page.output
    for name in ("index.html", "user.html"):
        for kind in "図表":
            found = [int(n) for n in re.findall(rf"<figcaption>{kind}(\d+)", files[name])]
            assert found == list(range(1, len(found) + 1)) and found, (name, kind)


def test_figures_have_a_name_and_a_description(files):
    """図は SVG で描き、読み上げに使う題と説明を付ける。画像ファイルは使わない。"""
    for name, text in files.items():
        if name.endswith(".html"):
            assert "<img" not in text
            for svg in re.findall(r"<svg.*?</svg>", text, re.S):
                assert 'role="img"' in svg and "<title id=" in svg and "<desc id=" in svg


def test_defaults_match_the_bot(files):
    config = Config(token="x", post_channel_id=1, reveal_channel_id=2)
    assert pages.DEFAULTS == {
        "retention_days": str(config.retention_days), "backup_days": str(config.backup_max_days)}
    text = files["user.html"]
    assert "{{" not in text and "最初の設定" in text and "行いません" not in text


def test_public_pages_say_the_chosen_number_instead_of_a_fixed_one(files):
    """開示の絵文字と数はサーバーごとに違う。公開ページでは固定の数を書かず、「指定の数」と書く。"""
    for name in ("index.html", "user.html", "terms.html", "privacy.html", "setup.html"):
        assert not re.search(r"9 ?個|決められた数", files[name]), name
    assert files["user.html"].count("指定の数") >= 4 and "指定の数" in files["index.html"]
    assert "カスタム絵文字" in files["index.html"] and "カスタム絵文字" in files["setup.html"]


def test_setup_page_leads_to_official_guides_and_asks_only_needed_permissions(files):
    """導入ガイドは、段階ごとに公式の説明へ誘導する。招待の権限は、表の6つと同じ数にする。"""
    import discord
    text = files["setup.html"]
    for url in ("https://discord.com/developers/applications", "https://docs.discord.com/developers/", "https://support.discord.com/hc/",
                "https://docs.docker.com/engine/install/"):
        assert url in text, url
    needed = discord.Permissions(view_channel=True, send_messages=True, embed_links=True, read_message_history=True,
                                 attach_files=True, add_reactions=True)
    assert f"permissions={needed.value}" in text and f"<code>{needed.value}</code>" in text


def test_nothing_is_loaded_from_outside(files):
    for name, text in files.items():
        if name.endswith(".html"):
            assert "<script" not in text and "default-src 'none'" in text
            assert not re.search(r'(?:src|href)="(?:http:)?//', text)
    assert "http" not in files["site.css"]


def test_links_to_files_outside_the_site_go_to_the_repository(files):
    builder = pages.SiteBuilder("https://github.com/example/repo")
    assert builder.resolve("../LICENSE") == "https://github.com/example/repo/blob/main/LICENSE"
    assert 'href="user.html"' in files["admin.html"] and 'href="privacy.html"' in files["terms.html"]


@pytest.mark.parametrize("html,expected", [
    ('<a href="none.html">x</a>', "行き先のない"), ('<img src="https://example.com/a.png">', "外部から"),
    ("<div><p>x</div>", "崩れて"), ('<p id="a"></p><p id="a"></p>', "重なって"), ("{{x}}", "差し込み忘れ")])
def test_check_finds_problems(html, expected):
    assert any(expected in p for p in pages.check({"a.html": html}))


def test_unknown_placeholder_and_missing_link_stop_the_build():
    with pytest.raises(pages.BuildError):
        pages.SiteBuilder.fill_defaults("{{unknown}}")
    with pytest.raises(pages.BuildError):
        pages.SiteBuilder("https://example.com").resolve("none.md")

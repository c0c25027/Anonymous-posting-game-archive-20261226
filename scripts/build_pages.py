#!/usr/bin/env python3
"""docs/ の文書から、公開ページ(GitHub Pages)を作ります。

文書の正本は docs/*.md です。Discord の中で見せる利用者マニュアル・利用規約と同じファイルを使い、二重に管理しません。
見た目の部品は docs/site/ にあります。1ページの並びは、現在地・題・更新日・導入・目次・本文と、横の欄(要点と関連)です。

使い方:
    pip install -r docs/site/requirements.txt
    python scripts/build_pages.py [--out _site] [--repo https://github.com/持ち主/名前]

動作:
    - 開示の絵文字と必要な数は、サーバーごとに違うので「指定の数」のように書き換えます。保存する日数は、Bot の最初の値に置き換えます。
    - 出力先に前の結果があれば、このスクリプトが作るファイルだけを書き直します。
    - 差し込み忘れ、行き先のないリンク、外部からの読み込みがあれば、理由を出して失敗します。

戻り値:
    0: 作れました / 1: 点検で問題が見つかりました
"""
from __future__ import annotations

import argparse
import html
import re
import sys
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
SITE = DOCS / "site"
DEFAULT_REPO = "https://github.com/c0c25027/Anonymous-posting-game"
CSS_FILES = ("tokens.css", "base.css", "components.css", "site.css")

# 設定値の代わりに載せる、Bot の最初の値です(backend/src/bot/config.py と同じ値にします。テストで確かめています)
DEFAULTS = {"retention_days": "90", "backup_days": "14"}
# サーバーごとに違う設定を伝える文は、公開ページ向けの文に置き換えます
REPLACEMENTS = {
    "開示を求める絵文字({{reveal_emoji}})のリアクションが{{reaction_threshold}}個付くか、": "開示を求める絵文字のリアクションが指定の数だけ付くか、",
    "開示を求める絵文字({{reveal_emoji}})のリアクションが**{{reaction_threshold}}個**(Bot 自身の1個を含む)付くと、":
        "開示を求める絵文字のリアクションが**指定の数**(Bot 自身の1個を含む)だけ付くと、",
    "今の設定は「{{weekly_status}}」です。": "行うかどうかと、曜日・時刻・件数は、サーバーごとに違います。",
}
# 文書から作った HTML に付ける、見た目の部品です
MARKUP = {
    "<table>": '<div class="table-wrap" tabindex="0" role="region" aria-label="表"><table class="table">',
    "</table>": "</table></div>",
}
VOID_TAGS = {"meta", "link", "br", "hr", "img"}  # 閉じるタグのない要素です
DEFAULTS_NOTE = ("開示を求める絵文字と「指定の数」は、管理者がサーバーごとに決めます。保存する日数は、Bot の最初の設定で書いています。"
                 "あなたのサーバーの今の設定は、Discord の「ユーザーマニュアル」ボタンで確かめてください。")


@dataclass(frozen=True)
class Page:
    """1ページ分の設定です。

    Attributes:
        source: 元の文書のファイル名です(docs/ から見た場所)。
        output: 作る HTML のファイル名です。
        nav: 上の案内に出す名前です。空なら、下の案内だけに出します。
        reader: 読む人です。題の下に、小さなラベルで出します。
        description: 検索結果などに出る説明です。
        updated: 更新した日です(年-月-日)。
        points: 横の欄に出す、このページの要点です。
        related: 横の欄に出す、関連するページのファイル名です。
        note: 目次の前に出す補足です。
        figures: 見出しの文と、その見出しの部分の終わりに入れる図の名前です。
    """

    source: str
    output: str
    nav: str
    reader: str
    description: str
    updated: str
    points: tuple[str, ...]
    related: tuple[str, ...]
    note: str = ""
    figures: dict[str, tuple[str, ...]] = field(default_factory=dict)


PAGES = (
    Page("user-manual.md", "user.html", "使い方", "投稿する人向け",
         "匿名投稿 Bot で投稿するまでの手順と、投稿した人が公開される条件の説明です。", "2026-12-24",
         ("規約を読んで同意するのは、はじめての1回だけ", "公開されるのは、リアクションが集まったときと、抽選に当たったとき",
          "消した投稿は公開されない"), ("terms.html", "privacy.html"), DEFAULTS_NOTE,
         {"1. 投稿するまで": ("post-steps",), "手順1 ボタンを押す": ("screen-channel",),
          "手順2 利用規約を読む": ("screen-terms",), "手順3 公開の条件を確かめて同意する": ("screen-consent",),
          "手順4 書いて送信する": ("screen-form",), "手順5 投稿番号を控える": ("screen-done",),
          "2. 投稿したあとに起きること": ("reveal-flow",), "3. だれに何が見えるか": ("who-can-see",)}),
    Page("terms.md", "terms.html", "利用規約", "投稿する人向け",
         "匿名投稿 Bot で投稿する人の利用規約です。匿名性の範囲、投稿者の開示、禁止事項を定めます。", "2026-12-24",
         ("完全な匿名性は保証しない(第5条・第6条)", "13歳以上。18歳未満は保護者の同意が必要(第3条)", "同意は /my_data でいつでも撤回できる(第4条)",
          "違反すると、投稿の削除と停止がある(第9条)"), ("user.html", "privacy.html")),
    Page("privacy-policy.md", "privacy.html", "", "投稿する人向け",
         "匿名投稿 Bot が保存する情報と、使い道、保存する期間、消し方の説明です。", "2026-12-24",
         ("投稿の本文は、データベースに保存しない", "投稿した人の ID は、期限が過ぎたら消す", "確認と削除は /my_data でできる"),
         ("terms.html", "user.html")),
    Page("setup-guide.md", "setup.html", "導入方法", "管理者向け",
         "匿名投稿 Bot を自分の Discord サーバーに招待し、コンピューターで動かすまでの手順です。", "2026-12-24",
         ("Discord での準備、招待、起動の順に進む", "開示を求める絵文字は、サーバーのカスタム絵文字にもできる", "トークンはだれにも見せない"),
         ("admin.html", "terms.html", "user.html"),
         figures={"1. 用意するもの": ("setup-flow",), "開示の絵文字を選ぶ": ("emoji-choice",)}),
    Page("admin-manual.md", "admin.html", "運用ガイド", "管理者向け",
         "匿名投稿 Bot の公開の条件の決め方、通報への対応、更新とやめ方の説明です。", "2026-12-24",
         ("投稿した人の ID を預かる立場になる", "必要な数と抽選の変更は、これから書かれる投稿だけに使う", "更新の前に、バックアップが作られる"),
         ("setup.html", "terms.html", "privacy.html")),
)
TOP_DESCRIPTION = "Discord で動かす、匿名と開示の緊張感を楽しむ投稿 Bot の公式ページです。"


@dataclass(frozen=True)
class Heading:
    """目次に出す見出しです。

    Attributes:
        id: 見出しに付ける id です。
        level: 見出しの段です(2 か 3)。
        title: 見出しの文です。
    """

    id: str
    level: int
    title: str


class BuildError(Exception):
    """文書や部品に問題があり、ページを作れないときの例外です。"""


class SiteBuilder:
    """文書を読み、HTML を組み立て、点検して書き出します。"""

    def __init__(self, repo: str) -> None:
        """変換の準備をします。

        Args:
            repo: リポジトリの URL です。公開ページにない文書へのリンクに使います。
        """
        self.repo = repo.rstrip("/")
        self.markdown = MarkdownIt("commonmark", {"html": False}).enable("table")
        self.template = (SITE / "template.html").read_text(encoding="utf-8")
        self.links = {page.source: page.output for page in PAGES}
        self.names = {page.output: self.title_of(page) for page in PAGES}

    @staticmethod
    def title_of(page: "Page") -> str:
        """文書の1行目から、題を読み取ります。題がなければ失敗します。"""
        line = (DOCS / page.source).read_text(encoding="utf-8").partition("\n")[0]
        if not line.startswith("# "):
            raise BuildError(f"1行目が題ではありません: {page.source}")
        return line[2:].strip()

    def figure(self, name: str) -> str:
        """図の HTML を返します。

        Args:
            name: docs/site/figures/ のファイル名(拡張子なし)です。
        """
        path = SITE / "figures" / f"{name}.html"
        if not path.is_file():
            raise BuildError(f"図がありません: {name}")
        return path.read_text(encoding="utf-8")

    @staticmethod
    def number(text: str) -> str:
        """図と表の番号({{no}})を、ページの先頭から順に付けます。図と表は、別々に数えます。"""
        counts = {"図": 0, "表": 0}

        def count(match: re.Match[str]) -> str:
            """見つけた図か表の番号を、1つ進めて返します。"""
            counts[match.group(1)] += 1
            return f"{match.group(1)}{counts[match.group(1)]}"
        return re.sub(r"([図表])\{\{no\}\}", count, text)

    @staticmethod
    def fill_defaults(text: str) -> str:
        """設定値の差し込み欄を、Bot の最初の値に置き換えます。知らない欄が残っていれば失敗します。"""
        for old, new in REPLACEMENTS.items():
            text = text.replace(old, new)
        text = re.sub(r"\{\{(\w+)\}\}", lambda m: DEFAULTS.get(m.group(1), m.group(0)), text)
        left = re.search(r"\{\{\w+\}\}", text)
        if left:
            raise BuildError(f"差し込めない欄があります: {left.group(0)}")
        return text

    def resolve(self, href: str) -> str:
        """文書の中のリンクを、公開ページのリンクに直します。

        Args:
            href: 文書に書かれたリンクです。

        Returns:
            公開ページにある文書ならそのページ、ほかのファイルならリポジトリの URL です。
        """
        if re.match(r"[a-z]+:|#", href):
            return href
        path, _, anchor = href.partition("#")
        if path in self.links:
            return self.links[path] + (f"#{anchor}" if anchor else "")
        target = (DOCS / path).resolve()
        if not target.exists() or ROOT not in target.parents:
            raise BuildError(f"行き先がありません: {href}")
        return f"{self.repo}/blob/main/{target.relative_to(ROOT).as_posix()}"

    def convert(self, text: str, figures: dict[str, tuple[str, ...]]) -> tuple[str, str, list["Heading"]]:
        """Markdown を HTML にします。

        Args:
            text: 本文です。
            figures: 見出しの文と、その見出しの部分の終わり(次の見出しの前)に入れる図の名前です。

        Returns:
            (最初の見出しより前の HTML, 残りの HTML, 目次に出す見出し)です。
        """
        tokens = self.markdown.parse(text)
        contents: list[Heading] = []
        waiting: tuple[str, ...] = ()
        rest = dict(figures)
        out: list[str] = []
        start = 0

        def flush(end: int) -> None:
            """ここまでの部分を HTML にし、待っていた図を続けて入れます。"""
            nonlocal start, waiting
            part = self.markdown.renderer.render(tokens[start:end], self.markdown.options, {})
            for old, new in MARKUP.items():  # 図の HTML には及ばないように、文書から作った部分だけを直します
                part = part.replace(old, new)
            out.append(part)
            out.extend(self.figure(name) for name in waiting)
            start, waiting = end, ()

        boxes = 0
        for i, token in enumerate(tokens):
            if token.type == "heading_open" and token.tag in ("h2", "h3"):
                flush(i)
                title = tokens[i + 1].content
                heading = Heading(f"s{len(contents) + 1}", int(token.tag[1]), title)
                token.attrSet("id", heading.id)
                contents.append(heading)
                waiting = rest.pop(title, ())
            elif token.type == "blockquote_open":  # 最初の引用は結論の箱(1ページに1つ)、ほかは注意の箱です
                boxes += 1
                token.attrSet("class", "keypoint" if boxes == 1 else "notice notice--warn")
            for child in token.children or []:
                if child.type == "link_open":
                    child.attrSet("href", self.resolve(str(child.attrGet("href"))))
        flush(len(tokens))
        if rest:
            raise BuildError(f"図を入れる見出しがありません: {', '.join(rest)}")
        first = next((n for n, part in enumerate(out) if part.startswith("<h2")), len(out))
        return "".join(out[:first]), "".join(out[first:]), contents

    @staticmethod
    def toc(contents: list["Heading"]) -> str:
        """目次を作ります。大きい見出しは番号つき、その下の見出しは印のない一覧にします。

        条文(「第1条」で始まる見出し)の文書では、見出しにある番号をそのまま見せます。

        Args:
            contents: 見出しです(本文に出る順)。
        """
        articles = bool(contents) and contents[0].title.startswith("第")
        out = '<ol class="toc--articles">' if articles else "<ol>"
        level = 0
        for heading in contents:
            name = html.escape(re.sub(r"^[0-9]+[.] ", "", heading.title))
            if heading.level == 2:
                out += ("</ul></li>" if level == 3 else "</li>" if level else "") + f'<li><a href="#{heading.id}">{name}</a>'
            else:
                out += ("" if level == 3 else "<ul>") + f'<li><a href="#{heading.id}">{name}</a></li>'
            level = heading.level
        return out + ("</ul></li>" if level == 3 else "</li>" if level else "") + "</ol>"

    def wrap(self, title: str, description: str, body: str, current: str) -> str:
        """共通の枠(見出し・案内・下の欄)に、本文を入れます。

        Args:
            title: ページの題です。
            description: ページの説明です。
            body: 本文の HTML です。
            current: 今のページのファイル名です(案内で、今の場所を示すために使います)。
        """
        def item(url: str, name: str) -> str:
            mark = ' aria-current="page"' if url == current else ""
            return f'<li><a href="{url}"{mark}>{html.escape(name)}</a></li>'
        nav = item("index.html", "トップ") + "".join(item(p.output, p.nav) for p in PAGES if p.nav)
        footer = "".join(item(p.output, self.names[p.output]) for p in PAGES) + item(self.repo, "ソースコード(GitHub)")
        body = self.number(body)
        values = {"title": html.escape(title), "description": html.escape(description), "nav": nav,
                  "footer": footer, "body": body}
        return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], self.template)

    def document(self, page: Page) -> str:
        """文書1つを、1ページの HTML にします。

        Args:
            page: ページの設定です。
        """
        name = html.escape(self.names[page.output])
        text = self.fill_defaults((DOCS / page.source).read_text(encoding="utf-8")).partition("\n")[2]
        intro, body, contents = self.convert(text, page.figures)
        year, month, day = (int(x) for x in page.updated.split("-"))
        note = f'<div class="notice"><p>{html.escape(page.note)}</p></div>' if page.note else ""
        points = "".join(f"<li>{html.escape(x)}</li>" for x in page.points)
        related = "".join(f'<li><a href="{x}">{html.escape(self.names[x])}</a></li>' for x in page.related)
        main = f"""<div class="container layout-read__body">
<main class="read-main" id="main">
<nav class="breadcrumb" aria-label="現在地"><ol><li><a href="index.html">トップ</a></li><li aria-current="page">{name}</li></ol></nav>
<article class="article">
<h1>{name}</h1>
<div class="entry-meta"><span>更新 <time datetime="{page.updated}">{year}年{month}月{day}日</time></span><span class="badge">{html.escape(page.reader)}</span></div>
{intro}{note}
<nav class="toc" id="toc" aria-labelledby="toc-title"><span class="toc__title" id="toc-title">目次</span>{self.toc(contents)}</nav>
{body}</article>
</main>
<aside class="read-side" aria-label="このページの補足">
<h2>このページの要点</h2><ul>{points}</ul>
<h2>関連するページ</h2><ul>{related}</ul>
<p><a href="#toc">目次へ戻る</a></p>
</aside>
</div>"""
        return self.wrap(f"{self.names[page.output]} | Anonymous-posting-game", page.description, main, page.output)

    def top(self) -> str:
        """トップページの HTML を作ります。"""
        body = re.sub(r"\{\{figure:([\w-]+)\}\}", lambda m: self.figure(m.group(1)),
                      (SITE / "index.html").read_text(encoding="utf-8"))
        return self.wrap("Anonymous-posting-game | 匿名で投稿できる。でも、ばれるかもしれない。", TOP_DESCRIPTION,
                         f'<main id="main">{body}</main>', "index.html")

    def build(self) -> dict[str, str]:
        """すべてのファイルを作り、点検します。

        Returns:
            ファイル名と中身です。

        Raises:
            BuildError: 問題が見つかったときです。
        """
        files = {"index.html": self.top(), **{p.output: self.document(p) for p in PAGES}}
        files["site.css"] = "\n".join((SITE / "css" / name).read_text(encoding="utf-8") for name in CSS_FILES)
        files["favicon.svg"] = (SITE / "favicon.svg").read_text(encoding="utf-8")
        problems = check(files)
        if problems:
            raise BuildError("\n".join(problems))
        return files


class _Collector(HTMLParser):
    """点検のために、id・リンク・読み込みを集め、タグの閉じ忘れを調べます。"""

    def __init__(self) -> None:
        """空の状態で始めます。"""
        super().__init__()
        self.ids: list[str] = []
        self.links: list[str] = []
        self.loads: list[str] = []
        self.tags: set[str] = set()
        self.open: list[str] = []
        self.broken: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """タグごとに、必要な属性を集めます。"""
        values = {k: v or "" for k, v in attrs}
        self.tags.add(tag)
        if tag not in VOID_TAGS:
            self.open.append(tag)
        if "id" in values:
            self.ids.append(values["id"])
        if tag == "a":
            self.links.append(values.get("href", ""))
        elif "src" in values:
            self.loads.append(values["src"])
        elif tag == "link":
            self.loads.append(values.get("href", ""))

    def handle_endtag(self, tag: str) -> None:
        """閉じるタグが、直前に開いたタグと合っているかを確かめます。"""
        if self.open and self.open[-1] == tag:
            self.open.pop()
        else:
            self.broken.append(tag)


def check(files: dict[str, str]) -> list[str]:
    """作ったページを点検します。

    Args:
        files: ファイル名と中身です。

    Returns:
        問題の説明です。なければ空です。
    """
    problems: list[str] = []
    pages = {}
    for name, text in files.items():
        if name.endswith(".html"):
            pages[name] = _Collector()
            pages[name].feed(text)
            if "{{" in text:
                problems.append(f"{name}: 差し込み忘れがあります")
    for name, page in pages.items():
        for one in {i for i in page.ids if page.ids.count(i) > 1}:
            problems.append(f"{name}: id が重なっています: {one}")
        if page.broken or page.open:
            problems.append(f"{name}: タグの対応が崩れています: {(page.broken or page.open)[:3]}")
        if "script" in page.tags:
            problems.append(f"{name}: スクリプトは使いません")
        problems += [f"{name}: 外部からの読み込みか、ないファイルです: {x}" for x in page.loads if x not in files]
        for link in page.links:
            if link.startswith("https://"):
                continue
            path, _, anchor = link.partition("#")
            target = path or name
            if target not in pages or (anchor and anchor not in pages[target].ids):
                problems.append(f"{name}: 行き先のないリンクです: {link}")
    if re.search(r"@import|url\((?!['\"]?data:)", files.get("site.css", "")):
        problems.append("site.css: 外部からの読み込みは使いません")
    return problems


def main() -> int:
    """引数を読み、ページを作って書き出します。"""
    parser = argparse.ArgumentParser(description="docs/ の文書から、公開ページを作ります。")
    parser.add_argument("--out", type=Path, default=ROOT / "_site", help="出力先のフォルダです")
    parser.add_argument("--repo", default=DEFAULT_REPO, help="リポジトリの URL です")
    args = parser.parse_args()
    try:
        files = SiteBuilder(args.repo).build()
    except BuildError as e:
        print(f"公開ページを作れませんでした:\n{e}", file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (args.out / name).write_text(text, encoding="utf-8")
    print(f"{len(files)} 個のファイルを作りました: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

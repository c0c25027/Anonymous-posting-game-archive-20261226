"""ユーザーマニュアルと利用規約の組み立てです。

本文の正本は `docs/user-manual.md` と `docs/terms.md`(コンテナ内は `/app/` の直下)です。公開ページも同じ
ファイルから作ります。Discord の中では、次のように見せます。
    - 匿名性の要点と、このサーバーの今の設定値・FAQ は、いつも Discord の中で(本人にだけ)見せます。
    - マニュアルと規約の全文は、公開ページの URL(MANUAL_URL・TERMS_URL)があればリンクで、なければ
      Discord の中で見せます。
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from ..config import Config
from ..database.repositories import SettingsRepository, SupportRepository
from .common import split_text
from .conditions import ConditionsReader

log = logging.getLogger(__name__)

_PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
_LOCAL_LINK = re.compile(r"\[([^\]]+)\]\((?!https?:)[^)]+\)")  # ほかの文書へのリンク(Discord では開けません)
UNAVAILABLE = "ユーザーマニュアルを読み込めませんでした。お手数ですが、管理者にお知らせください。"
TERMS_UNAVAILABLE = "利用規約を読み込めませんでした。お手数ですが、管理者にお知らせください。"


class ManualService:
    """要点・全文・FAQ の組み立てと分割を受け持ちます。"""

    def __init__(self, config: Config, settings: SettingsRepository, support: SupportRepository) -> None:
        """依存を受け取ります。

        Args:
            config: 設定です(文書のファイルの場所・公開ページの URL)。
            settings: 設定の取得元です。
            support: FAQ の取得元です。
        """
        self.config, self.support = config, support
        self.conditions = ConditionsReader(settings, config)
        self._texts: dict[Path, str] = {}

    def _load(self, path: Path) -> str | None:
        """文書のファイルを読みます(一度読めたら保持します)。読めなければ None です。

        Args:
            path: ファイルの場所です。
        """
        if path not in self._texts:
            try:
                self._texts[path] = _LOCAL_LINK.sub(r"\1", path.read_text(encoding="utf-8"))
            except OSError as e:
                log.warning("document could not be read: %s (%s)", path.name, type(e).__name__)
                return None
        return self._texts[path]

    def terms_pages(self) -> list[str]:
        """利用規約の全文を、1900字までの塊に分けて返します。読めないときは案内の文だけです。"""
        text = self._load(self.config.terms_file)
        return split_text(text.rstrip(), keep_headings=True) if text else [TERMS_UNAVAILABLE]

    async def values(self) -> dict[str, str]:
        """本文の `{{名前}}` に差し込む、今の設定値を返します。"""
        cond = await self.conditions.read()
        return {"reaction_threshold": str(cond.threshold), "reveal_emoji": cond.emoji,
                "weekly_status": cond.weekly_label, "retention_days": str(cond.retention_days),
                "backup_days": str(self.config.backup_max_days)}

    async def summary(self) -> str:
        """匿名性の要点と、このサーバーの今の設定をまとめた短い文を返します。"""
        cond = await self.conditions.read()
        return (
            "## 📖 使い方の要点\n"
            "**完全な匿名ではありません。** ふだんは名前が出ませんが、次のときに投稿者として開示されます。\n"
            f"- 投稿に {cond.emoji} が **{cond.threshold}個**（Bot の1個を含む）付いたとき\n"
            f"- 週次の抽選で選ばれたとき（今の設定: {cond.weekly_label}）\n\n"
            "**知っておいてほしいこと**\n"
            f"- Bot は投稿者の ID を{cond.retention_days}日保存します。Bot の画面には出ませんが、"
            "管理者は、データベースを開くと投稿者を確認できます\n"
            "- 必要な数と抽選の条件は、投稿したときのものを使います。絵文字が変わったときは、前の投稿でも新しい絵文字を数えます\n"
            "- 投稿を削除すると、その後は開示されません（📢 ボタン）。開示の後に消すと、開示の表示も消えます\n"
            "- 自分のデータの確認・同意の取り消し・削除は `/my_data` でできます")

    async def faq_section(self) -> str:
        """このサーバーの FAQ を返します。登録がなければ空文字です。"""
        rows = await self.support.list_faq()
        if not rows:
            return ""
        return "## よくある質問\n\n" + "\n\n".join(f"**Q. {r['question']}**\nA. {r['answer']}" for r in rows)

    async def full(self) -> str:
        """全文を返します(設定値を差し込みます)。読めないときは案内の文だけです。"""
        template = self._load(self.config.manual_file)
        if template is None:
            return UNAVAILABLE
        values = await self.values()
        return _PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), template).rstrip()

    async def pages(self) -> list[str]:
        """本人にだけ見せる文を、1900字までの塊に分けて返します。

        Returns:
            公開ページの URL があれば「要点と FAQ」、なければ「要点・全文・FAQ」です。
        """
        parts = [await self.summary()]
        if not self.config.manual_url:
            parts.append(await self.full())
        parts.append(await self.faq_section())
        return split_text("\n\n".join(p for p in parts if p), keep_headings=True)

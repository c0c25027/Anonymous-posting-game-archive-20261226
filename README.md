# Anonymous Posting Game

![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Python](https://img.shields.io/badge/Python-3776AB?logo=python&logoColor=white)
![uv](https://img.shields.io/badge/uv-DE5FE9?logo=uv&logoColor=white)

[導入ガイド](docs/setup-guide.md) · [遊び方](docs/user-manual.md) · [管理者向け設定](docs/admin-manual.md) · [変更履歴](CHANGELOG.md)

Discord サーバーで動かす、匿名投稿の Bot です。投稿者はランダムな表示名で投稿します。ただし、開示を求める絵文字のリアクションが指定の数だけ付くか、週次の抽選に当たると、投稿者が公開されます。**「ばれるかもしれない」という緊張感を楽しむためのもの**で、完全な匿名を守るためのものではありません。

> [!IMPORTANT]
> 投稿者の Discord ID は、データベースに90日(変更できます)保存されます。Bot を動かしている管理者は、投稿者を確認できます。相談窓口や内部通報など、匿名であることが欠かせない用途には使わないでください。

> [!NOTE]
> 実際の Discord での動作確認は、まだ終わっていません。はじめは、テスト用のサーバーで試してください。

## できること

| 分類 | 内容 |
|---|---|
| 投稿 | ボタンから匿名で投稿できます。表示名は1000件からくじ引きで決まり、投稿番号と返信も使えます |
| 画像・音声・動画 | 1回に4個まで。元のファイル名と、作者名・場所などの付加情報を消してから投稿します |
| 開示 | 開示を求める絵文字のリアクションが指定の数に達すると、投稿者を公開します。週次の抽選でも公開できます(最初はオフ) |
| 絵文字のカスタム | 開示を求める絵文字を自由に決められます。サーバーに登録した、オリジナルのカスタム絵文字も使えます |
| 規約と同意 | はじめて投稿する前に利用規約へ案内し、公開の条件を見せて同意を取ります。条件が変わると、次の投稿の前に知らせます |
| 本人による管理 | 自分の投稿の削除、同意の取り消し、自分のデータの削除ができます。削除した投稿は開示されません |
| サーバーの管理 | サーバー独自のルール、通報、質問の受付、投稿の停止ができます。停止しても、だれを止めたのかは表示されません |
| 運用 | 自動のバックアップと復旧、保存期間を過ぎた ID の消去、管理者への通知があります |

投稿の本文は、データベース・記録・通知に残しません。外部のサービスにも送りません。

## セットアップ

```bash
git clone https://github.com/c0c25027/Anonymous-posting-game.git
cd Anonymous-posting-game
```

必要なもの: Docker と Docker Compose が動くコンピューター、Discord のサーバーとアカウント

1. Discord の開発者向けの画面で Bot を作り、サーバーに招待します。
2. `bash scripts/setup.sh` を実行し、できた `.env` に、`DISCORD_BOT_TOKEN`、投稿先の `POST_CHANNEL_ID`、開示先の `REVEAL_CHANNEL_ID` など を書きます。
3. `sudo chown 10001:10001 data` を実行し、`bash scripts/app.sh up` で起動します。
4. Discord で `/setup_anon` を実行します。

画面ごとの手順と、Discord の公式の説明へのリンクは、[導入ガイド](docs/setup-guide.md)にあります。

## 文書

| 読む人 | 文書 |
|---|---|
| 投稿する人 | [利用者マニュアル](docs/user-manual.md)、[利用規約](docs/terms.md)、[プライバシーポリシー](docs/privacy-policy.md) |
| 管理者(Bot を導入して動かす人) | [導入ガイド](docs/setup-guide.md)、[管理者マニュアル](docs/admin-manual.md) |
| 開発する人 | 下の「開発」、[変更履歴](CHANGELOG.md) |

## 仕組み

Python(discord.py)と SQLite で動きます。開示は、次の順で判定します。

```mermaid
flowchart TD
    A[ボタンを押す] --> B{停止中や連投では?}
    B -->|はい| X[理由を本人に表示]
    B -->|いいえ| C{規約と条件に同意済み?}
    C -->|いいえ| D[利用規約に案内し、条件を見せて同意を取る] --> E
    C -->|はい| E[投稿。そのときの条件を一緒に保存]
    E --> F{リアクションが条件の数に達した<br/>または週次の抽選に当たった?}
    F -->|いいえ| G[匿名のまま。90日で ID を消去]
    F -->|はい| H{削除済み、または同意を取り消し済み?}
    H -->|はい| G
    H -->|いいえ| I[開示チャンネルに投稿者を公開]
```

| 場所 | 内容 |
|---|---|
| `backend/src/bot/cogs`・`ui` | コマンドと画面。処理は `services` に任せます |
| `backend/src/bot/services` | 投稿・開示・同意・停止・保存期間などの処理 |
| `backend/src/bot/database` | SQL と、データベースの形の移行 |
| `docs` | 文書。`docs/site` と `scripts/build_pages.py` で、公開ページを作ります |

## 開発

[uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13 以上と Bash を使います。標準は Python 3.15 です。CI では 3.12 でも検査します。音声・動画のテストには ffmpeg が必要です。

```bash
uv sync --locked
bash scripts/test.sh
```

Make があれば `make sync` と `make test` でも実行できます。`make lint` は静的検査のみ、`make ps` と `make logs` は Docker の状態とログを表示します。依存を変更したら `pyproject.toml` と `uv.lock` を一緒にコミットしてください。

不具合報告や変更提案は[貢献ガイド](.github/CONTRIBUTING.md)を参照してください。

テストは Discord に接続せず、代わりの部品で動きを確かめます。画面や権限を変えたときは、テスト用のサーバーでも確かめてください。

次のことは守ってください。

- 投稿者の ID を、投稿者以外が見る場所(投稿・返信・DM・記録・エラー)に出しません。
- 投稿の本文を、保存したり、外部のサービスへ送ったりしません。
- 投稿・開示・抽選など、今ある遊びを消したり弱めたりしません。

脆弱性を見つけたときは、Issue に書かず、[SECURITY.md](.github/SECURITY.md) の方法で知らせてください。

## ライセンス

[MIT License](LICENSE) です。イメージの中で使う ffmpeg は、Debian のパッケージとして入れる別のソフトウェアで、独自のライセンス(LGPL/GPL)があります。

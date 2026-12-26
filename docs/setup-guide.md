# 導入ガイド

この Bot を、自分の Discord サーバーに入れて動かすまでの手順です。Discord での準備、サーバーへの招待、コンピューターでの起動の順に進みます。

> **Bot のトークンは、だれにも見せないでください。** トークンを知っている人は、Bot を自由に動かせます。見られたかもしれないときは、すぐに作り直してください。

Discord の画面は更新で変わることがあります。このページと違うときは、各手順の「公式の説明」に従ってください。開発者向けの画面の項目名は英語の表示で書いています。

## 1. 用意するもの

- Discord のアカウント
- Bot を入れるサーバーと、そのサーバーの「サーバー管理」の権限。まだサーバーがないときは、先に作ります。
- いつも動かしておけるコンピューター。Raspberry Pi などの arm64 か、x86_64 で、Docker と Docker Compose が動くもの

公式の説明は次のとおりです。

- [サーバーの作り方](https://support.discord.com/hc/articles/204849977)(Discord)
- [Docker Engine の入れ方](https://docs.docker.com/engine/install/)(Docker、英語)。64ビットの Raspberry Pi OS では、[Debian 用の手順](https://docs.docker.com/engine/install/debian/)を使います。

## 2. Discord での準備

### 手順1 アプリケーションを作る

1. [Discord Developer Portal](https://discord.com/developers/applications) を開き、Discord のアカウントでログインします。
2. 「Create App」を押し、名前を入れて「Create」を押します。この名前が Bot の名前になります。
3. 「General Information」に出る「Application ID」を控えます。手順3で使います。

公式の説明: [はじめてのアプリを作る](https://docs.discord.com/developers/quick-start/getting-started)(英語)

### 手順2 自分だけが招待できる Bot にする

1. 左の「Installation」を開き、「Installation Contexts」は「Guild Install」だけを選びます。
2. 同じ画面の「Install Link」を「None」にして、保存します。
3. 左の「Bot」を開き、「Public Bot」をオフにします。ほかの人が、別のサーバーへ招待できなくなります。オフにできないときは、「Install Link」が「None」になっているかを確かめてください。
4. 「Privileged Gateway Intents」の3つは、すべてオフのままにします。この Bot は使いません。
5. 「Token」の「Reset Token」を押し、出てきたトークンを控えます。もう一度は表示されないので、なくしたら作り直します。

公式の説明: [アプリの設定](https://docs.discord.com/developers/resources/application)と [Bot の追加と公開範囲](https://docs.discord.com/developers/topics/oauth2)(どちらも英語)

### 手順3 サーバーに招待する

次の URL の `アプリケーションID` を、手順1で控えた数字に置き換えて、ブラウザーで開きます。サーバーを選び、権限を確かめて認証すると、Bot がメンバーの一覧に出ます。まだ起動していないので、オフラインのままです。

```text
https://discord.com/oauth2/authorize?client_id=アプリケーションID&scope=bot+applications.commands&permissions=117824
```

`117824` は、次の6つの権限を合わせた数です。「管理者」の権限は要りません。

| 権限 | 使う理由 | 投稿チャンネル | 開示チャンネル |
|---|---|---|---|
| チャンネルを見る | 投稿とリアクションを確かめる | 必要 | 必要 |
| メッセージを送信 | 投稿と開示を出す | 必要 | 必要 |
| 埋め込みリンク | 投稿を枠つきで表示する | 必要 | 必要 |
| メッセージ履歴を読む | リアクションの数を数える | 必要 | 必要 |
| ファイルを添付 | 画像・音声・動画を出す | 必要 | 不要 |
| リアクションの追加 | はじめの1個を付ける | 必要 | 不要 |

公式の説明: [Bot を追加する URL](https://docs.discord.com/developers/topics/oauth2)、[権限の一覧と数](https://docs.discord.com/developers/topics/permissions)(どちらも英語)

### 手順4 チャンネルを作る

1. サーバーに、「投稿チャンネル」と「開示チャンネル」にするテキストチャンネルを作ります。名前は自由です。
2. 見られる人を限ったチャンネルにするときは、チャンネルの権限の設定で Bot を加え、上の表の権限を許可します。
3. 投稿チャンネルでは、ほかの人の「メッセージを送信」を禁止しておくと、投稿ボタンがいつもいちばん下に残ります。Bot には許可してください。

公式の説明: [ロールと権限の設定](https://support.discord.com/hc/articles/206029707)、[チャンネルの権限の一覧](https://support.discord.com/hc/en-us/articles/10543994968087)(Discord)

### 手順5 ID を控える

ユーザー設定の「詳細設定」で「開発者モード」をオンにすると、チャンネルやユーザーを右クリックしたときのメニューから ID をコピーできます。スマートフォンでは、チャンネルは長押し、ユーザーはプロフィールの右上の「…」から選びます。次の3つを控えてください。

- 投稿チャンネルの ID
- 開示チャンネルの ID
- 自分のユーザー ID

公式の説明: [ユーザー・サーバー・メッセージの ID を調べる](https://support.discord.com/hc/articles/206346498)(Discord)

## 3. コンピューターで動かす

### 手順6 ファイルを受け取り、設定を書く

```bash
git clone https://github.com/c0c25027/Anonymous-posting-game.git
cd Anonymous-posting-game
bash scripts/setup.sh         # 設定を書く .env ができます
```

できた `.env` をエディターで開き、控えた値を書きます。

| 変数 | 必須 | 内容 |
|---|---|---|
| `DISCORD_BOT_TOKEN` | はい | 手順2で控えたトークン |
| `POST_CHANNEL_ID` | はい | 投稿チャンネルの ID |
| `REVEAL_CHANNEL_ID` | はい | 開示チャンネルの ID |
| `OWNER_USER_ID` | はじめの1回 | 自分のユーザー ID。Owner がいないときだけ、Owner として登録します |
| `TARGET_EMOJI` | いいえ | 開示を求める絵文字。空なら 🔍。決め方は下の「開示の絵文字を選ぶ」にあります |
| `TERMS_URL`、`PRIVACY_URL`、`MANUAL_URL` | 推奨 | 規約などの公開ページの URL。標準の文書を使うときは、`.env.example` に書いてある公式ページの URL をそのまま使えます |
| `GUILD_ID` | いいえ | 使えるサーバーの ID。空なら、投稿チャンネルがあるサーバーです |
| `RETENTION_DAYS` | いいえ | 投稿者の ID を保存する日数。最初は90日で、7日以上にします |

`TERMS_URL` が空のときは、規約の全文を Discord の中で表示します。ほかの変数と最初の値は、`.env.example` に書いてあります。

### 開示の絵文字を選ぶ

開示を求める絵文字はサーバーの雰囲気に合わせて自由に決められます。サーバーに登録した、オリジナルのカスタム絵文字も使えます。

- **ふつうの絵文字**: `TARGET_EMOJI=👀` のように、絵文字をそのまま書きます。
- **カスタム絵文字**: `TARGET_EMOJI=<:名前:ID>` の形で書きます。動く絵文字は `<a:名前:ID>` です。パソコンの Discord で `\:名前:` と送ると、この形が表示されます。

Bot を入れたサーバーに登録してある絵文字を選んでください。書き方が違うと、Bot は起動せず、記録に「設定エラー」と出ます。

公式の説明: [カスタム絵文字の書き方](https://docs.discord.com/developers/reference#message-formatting)(英語)

### 手順7 起動する

```bash
sudo chown 10001:10001 data   # Bot は uid 10001 で動きます
bash scripts/app.sh up        # 起動し、動き出すまで待ちます
bash scripts/app.sh logs      # 記録を見ます
```

記録に「slash commands synced」と「ready」が出れば完了です。Discord で、Bot がオンラインになります。

## 4. サーバーで使い始める

### 手順8 投稿ボタンを置く

1. `/setup_anon` で、投稿チャンネルに投稿ボタンを置きます。
2. `/show_settings` で、公開の条件を確かめます。変えるときは、[管理者マニュアル](admin-manual.md)の「公開の条件を決める」を見てください。
3. 必要なら `/set_rules` で、サーバーのルールを書きます。
4. `/admin_test` で、Bot からの DM が届くかを確かめます。届かないときは、サーバーのメンバーからの DM を許可してください。
5. 人を招く前に、テスト用のサーバーで、投稿、削除、開示、音声と動画の再生を一度試してください。

投稿する人の情報を預かる立場になるので、[管理者マニュアル](admin-manual.md)の「Bot 運用者が行うべきこと」も、使い始める前に読んでください。

## 5. うまくいかないとき

| 状況 | 確かめること |
|---|---|
| 「Public Bot」をオフにできない | 「Installation」の「Install Link」が「None」になっているか |
| 招待の画面にサーバーが出ない | そのサーバーの「サーバー管理」の権限があるか。ログインしているアカウントが合っているか |
| Bot がオフラインのまま | `bash scripts/app.sh logs` の内容。トークンの書き間違いが多いです |
| 起動してすぐ止まる | 記録に出る「設定エラー」の内容と、`.env` の書き間違い |
| コマンドが出てこない | 「slash commands synced」が記録に出ているか。出ていれば、Discord を開き直します |
| 「権限がありません」と出る | `OWNER_USER_ID` が自分のユーザー ID か。直したら起動し直します |
| 投稿に絵文字が付かない | `TARGET_EMOJI` の書き方と、「リアクションの追加」の権限 |

動き出した後の困りごとは[管理者マニュアル](admin-manual.md)の「困ったとき」にあります。

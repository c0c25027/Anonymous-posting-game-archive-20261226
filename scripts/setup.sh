#!/usr/bin/env bash
# =====================================================================
# setup.sh
#
# 目的:
#   cloneした直後に1回実行する初回セットアップです。PCを変えたときも実行します。
#
# 動作:
#   1. 必要なツール(git / docker / docker compose)の有無を確認します
#   2. .env がなければ .env.example から作成します
#   3. Gitフック(.githooks/)を有効にします(git config core.hooksPath)。
#      既に別の値が設定されている場合は、上書きしません
#   4. gitleaks の有無と、コミット用メールアドレスの設定を確認します(アドレスは表示しません)
#   5. データ置き場(data/)を作成します。DB とバックアップは、ここに保存されます
#
# 戻り値:
#   0: 完了(警告があっても続行します)/ 1: git がない、またはリポジトリ外で実行した
# =====================================================================
set -euo pipefail

# ---------------------------------------------------------------------
# warn: 警告メッセージを標準エラーに出します。
#   引数: $* メッセージ
# ---------------------------------------------------------------------
warn() { echo "  [警告] $*" >&2; }

# ---------------------------------------------------------------------
# ok: 成功メッセージを出します。
#   引数: $* メッセージ
# ---------------------------------------------------------------------
ok() { echo "  [OK] $*"; }

# ---------------------------------------------------------------------
# check_tools: 必要なツールの有無を確認します。git がなければ終了します。
# ---------------------------------------------------------------------
check_tools() {
  echo "1. ツールの確認"
  if ! command -v git >/dev/null 2>&1; then
    echo "  [エラー] git が見つかりません。インストールしてから再実行してください。" >&2
    exit 1
  fi
  ok "git"
  if command -v docker >/dev/null 2>&1; then
    ok "docker"
    if docker compose version >/dev/null 2>&1; then
      ok "docker compose"
    else
      warn "docker compose(v2)が使えません。Docker Desktop または compose プラグインを導入してください。"
    fi
  else
    warn "docker が見つかりません。アプリの起動に必要です。"
  fi
}

# ---------------------------------------------------------------------
# create_env: .env がなければ .env.example から作成します。既存の .env は上書きしません。
# ---------------------------------------------------------------------
create_env() {
  echo "2. .env の作成"
  if [[ -f .env ]]; then
    ok ".env は既にあります(上書きしません)"
  elif [[ -f .env.example ]]; then
    cp .env.example .env
    ok ".env を作成しました。DISCORD_BOT_TOKEN などの値を記入してください(Git には含まれません)。"
  else
    warn ".env.example がありません。"
  fi
}

# ---------------------------------------------------------------------
# enable_hooks: .githooks/ をこのリポジトリのGitフックとして有効にします。
#   core.hooksPath はclone(PC)ごとの設定のため、PCを変えたら再実行が必要です。
# ---------------------------------------------------------------------
enable_hooks() {
  echo "3. Gitフックの有効化"
  if [[ ! -d .githooks ]]; then
    ok ".githooks/ はありません(公開版のため、Git フックは使いません)"
    return 0
  fi
  local current
  current="$(git config --local core.hooksPath || true)"
  if [[ -n "$current" && "$current" != ".githooks" ]]; then
    # 他の仕組み(husky など)が設定している場合は、上書きしません
    warn "core.hooksPath は既に「${current}」に設定されています。上書きしません。"
    warn "  .githooks/pre-commit を使う場合は、その仕組みから呼び出してください。"
    return 0
  fi
  git config core.hooksPath .githooks
  chmod +x .githooks/* 2>/dev/null || true
  ok "core.hooksPath = .githooks"
}

# ---------------------------------------------------------------------
# check_safety: gitleaks の有無と、コミット用メールアドレスを確認します。
# ---------------------------------------------------------------------
check_safety() {
  echo "4. 誤コミット対策の確認"
  if command -v gitleaks >/dev/null 2>&1; then
    ok "gitleaks"
  else
    warn "gitleaks が見つかりません。コミット前の秘密情報検査が行われません。"
    warn "  macOS: brew install gitleaks / その他: https://github.com/gitleaks/gitleaks/releases"
  fi

  local email
  email=$(git config user.email || true)
  if [[ -z "$email" ]]; then
    warn "git の user.email が未設定です。"
  elif [[ "$email" != *"users.noreply.github.com" ]]; then
    # アドレスそのものは表示しません(端末の記録や画面共有に残さないためです)
    warn "user.email が GitHub の noreply アドレスではありません(git config user.email で確認できます)。"
    warn "  公開リポジトリでは、コミットにこのアドレスが残ります。意図したものか確認してください。"
  else
    ok "user.email は noreply アドレスです"
  fi
}

# ---------------------------------------------------------------------
# setup_project: この BOT 固有の準備です。データ置き場(data/)を作ります。
#   コンテナは非 root(uid 10001)で動くため、本番では data/ の所有者を合わせる必要があります。
# ---------------------------------------------------------------------
setup_project() {
  echo "5. データ置き場(data/)"
  mkdir -p data
  ok "data/ を用意しました(DB・バックアップ用。Git には含まれません)"
  warn "本番(Docker)では、コンテナの利用者(uid 10001)が書き込めるようにします: sudo chown 10001:10001 data"
}

main() {
  cd "$(dirname "${BASH_SOURCE[0]}")/.."
  git rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
    echo "[エラー] Gitリポジトリの中で実行してください(Gitフックを設定するためです)。" >&2
    exit 1
  }
  check_tools
  create_env
  enable_hooks
  check_safety
  setup_project
  echo "セットアップが終わりました。"
}

main "$@"

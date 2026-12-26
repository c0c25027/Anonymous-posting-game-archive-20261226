#!/usr/bin/env bash
# =====================================================================
# test.sh
#
# 目的:
#   リポジトリ内の全テストを実行する入口です。CI(.github/workflows/ci.yml)の考え方と同じです。
#
# 使い方:
#   bash scripts/test.sh             ruff の検査と、pytest によるテストを実行します
#   bash scripts/test.sh --no-lint   ruff を省略して、テストだけを実行します
#
# 前提:
#   Python 3.12 以上と、backend/requirements-dev.txt の導入(README の手順)。
#   音声・動画のテストには ffmpeg が必要です。
#   使う Python は環境変数 PYTHON で変えられます(既定は python3)。
#
# 動作:
#   - Discord には接続しません(フェイクで検証します)。実環境での確認は含みません。
#   - テストが0件のときは、成功とは見なさず失敗します(テストがないのに緑になるのを防ぐためです)。
#
# 戻り値:
#   0: 成功 / 1: 失敗、前提条件の不足、またはテストが0件 / 2: 使い方の誤り
# =====================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source-path=SCRIPTDIR
source "$SCRIPT_DIR/lib/common.sh"

# ---------------------------------------------------------------------
# require_python: Python と pytest が使えるかを確認します。
#   引数: $1 使う Python のコマンド名
#   戻り値: 0 使える。使えない場合は、理由を出して終了コード1で終了します
# ---------------------------------------------------------------------
require_python() {
  local py="$1"
  pt_has "$py" || pt_die 1 "${py} が見つかりません。Python 3.12 以上を導入してください。"
  "$py" -c 'import pytest' >/dev/null 2>&1 ||
    pt_die 1 "pytest が見つかりません。pip install -r backend/requirements-dev.txt を実行してください。"
}

# ---------------------------------------------------------------------
# run_lint: ruff でコードを検査します。
#   引数: $1 使う Python のコマンド名
#   動作: ruff が未導入なら警告だけを出して続けます(CI では必ず検査されます)
# ---------------------------------------------------------------------
run_lint() {
  local py="$1"
  if "$py" -m ruff --version >/dev/null 2>&1; then
    pt_info "== ruff"
    "$py" -m ruff check . ../scripts --config ruff.toml
  else
    pt_warn "ruff が見つからないため、コードの検査を省略します(backend/requirements-dev.txt に含まれます)。"
  fi
}

# ---------------------------------------------------------------------
# run_tests: pytest を実行します。
#   引数: $1 使う Python のコマンド名
#   動作: pytest は、テストが0件のとき終了コード5で終わります。成功とは扱いません
# ---------------------------------------------------------------------
run_tests() {
  local py="$1" code=0
  pt_info "== pytest"
  "$py" -m pytest -q || code=$?
  if [[ $code -eq 5 ]]; then
    pt_die 1 "テストが1件もありません。テストを追加してください。"
  fi
  return "$code"
}

# ---------------------------------------------------------------------
# main: 引数を解釈して、検査とテストを実行します。
#   引数: [--no-lint]
# ---------------------------------------------------------------------
main() {
  local lint=1 py="${PYTHON:-python3}"
  case "${1:-}" in
    "") ;;
    --no-lint) lint=0 ;;
    *)
      echo "usage: bash scripts/test.sh [--no-lint]" >&2
      exit 2
      ;;
  esac

  require_python "$py"
  cd "$(pt_root)/backend"
  if [[ $lint -eq 1 ]]; then
    run_lint "$py"
  fi
  run_tests "$py"
  pt_info "OK: 検査とテストがすべて成功しました。"
}

main "$@"

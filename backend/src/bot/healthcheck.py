"""Docker HEALTHCHECK 用。health ファイルの更新時刻が新しければ 0、古ければ 1 で終了する。"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

MAX_AGE_SECONDS = 180


def main() -> int:
    """health ファイルの鮮度を確認する。

    Returns:
        正常なら 0、ファイル無し・古い場合は 1。
    """
    path = Path(os.environ.get("DATA_DIR", "data")) / "health"
    try:
        return 0 if time.time() - path.stat().st_mtime < MAX_AGE_SECONDS else 1
    except OSError:
        return 1


if __name__ == "__main__":
    sys.exit(main())

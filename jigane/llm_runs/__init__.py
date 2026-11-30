"""LLM の起動、実行の記録、見積もりと使用量、使った額。"""

import sys


def codex_platform_supported() -> bool:
    return sys.platform in {"darwin", "linux"}  # noqa: TID251 Codex の対応 OS を判定する

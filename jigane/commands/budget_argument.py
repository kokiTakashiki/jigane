"""`run`、`estimate`、`debug prompt` が使う 1 起動の予算引数。"""

import argparse
import math
from typing import Any

from jigane.groups.definitions import DIAGRAM_SHAPE, GROUPS, PRINCIPLE_RUNS
from jigane.groups.policy_runs import PolicyShape
from jigane.llm_runs.defaults import resolve_run_defaults


def positive_finite_usd(text: str) -> float:
    """有限で 0 より大きい額だけを受ける。nan と inf は上限として効かない。"""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"数値ではありません: {text!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"有限で 0 より大きい額を渡してください: {text!r}")
    return value


def _budget_defaults_text() -> str:
    budgets = {
        group: resolve_run_defaults(group.identifier, None).budget.max_budget_usd
        for group in GROUPS
    }
    return "、".join(f"{group.label}は {budget:g} USD" for group, budget in budgets.items())


def principle_numbers_by(attribute: str) -> dict[Any, str]:
    """原則の組の値ごとに、その値を持つ原則の番号を「P1〜P4」のようにまとめる。"""
    numbers_by_value: dict[Any, list[str]] = {}
    for number, run in PRINCIPLE_RUNS.items():
        numbers_by_value.setdefault(getattr(run, attribute), []).append(number)
    return {
        value: numbers[0] if len(numbers) == 1 else f"{numbers[0]}〜{numbers[-1]}"
        for value, numbers in numbers_by_value.items()
    }


def _principle_limits_text() -> str:
    return "か ".join(
        f"{limit:g} USD（{numbers}）"
        for limit, numbers in principle_numbers_by("max_budget_usd").items()
    )


def _policy_diagram_text() -> str:
    total = DIAGRAM_SHAPE.max_budget_usd + sum(
        run.max_budget_usd for run in PRINCIPLE_RUNS.values()
    )
    return (
        f"方針の図の形は、既定では図の起動に {DIAGRAM_SHAPE.max_budget_usd:g} USD、"
        f"原則の起動に 1 本 {_principle_limits_text()}で、和は {round(total, 6):g} USD です。"
        "原則の起動は、その原則を問える図の形があるときだけ走ります。"
        "この値を渡すと図と原則のすべての起動の上限になり、"
        "実行全体の目安は最大でこの値の "
        f"{len(PRINCIPLE_RUNS) + 1} 倍です。"
    )


def add_max_budget_argument(parser: argparse.ArgumentParser) -> None:
    design_limit = PolicyShape.DESIGN.run_shape.max_budget_usd
    parser.add_argument(
        "--max-budget-usd-per-call",
        type=positive_finite_usd,
        default=None,
        help=(
            "1 回の起動前検査の上限です（USD）。"
            "有限で 0 より大きい値だけを受けます。"
            f"省略すると群の基準額（{_budget_defaults_text()}）と形ごとの既定を使います。"
            f"{_policy_diagram_text()}"
            f"設計書の形の基準額は {design_limit:g} USD です。"
            "設計書の形は起動が 1 回なので、この値が実行全体の目安になります。"
            "実装とセキュリティはシャードと役ごとに複数回起動するため、"
            "実行全体ではこの数倍を使うことがあります。"
            "入力と出力の見込みが起動前検査の上限に達する起動は見送ります。"
            "Claude Code CLI に渡す上限の目安は最後の往復で超えることがあります。"
            "Codex CLI を選んだ場合は jigane の起動前検査に適用します。"
            "estimate では、この値で上限を決めた見積もりを出します。"
        ),
    )

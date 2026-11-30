"""群・形・役から起動の既定と予算を決める。"""

from dataclasses import dataclass, replace

from jigane.groups.definitions import (
    GROUP_BY_ID,
    PRINCIPLE_RUNS,
    Effort,
    GroupId,
    RunShape,
)
from jigane.groups.policy_runs import PolicyRole, PolicyShape, role_of
from jigane.llm_runs import codex
from jigane.llm_runs.claude import RunBudget, RunSettings


@dataclass(frozen=True)
class RunDefaults:
    effort: Effort | None
    budget: RunBudget


def resolve_run_defaults(
    group: GroupId,
    shape: PolicyShape | None,
    *,
    max_budget_usd: float | None = None,
) -> RunDefaults:
    """群と形の表から起動のモデル、effort、基準予算を決める。

    方針は形と原則ごとの既定を使う。上限を明示すると全役に同じ額を使う。
    """
    group_shape: RunShape = GROUP_BY_ID[group].shape
    default_shape = shape.run_shape if shape is not None else group_shape

    def one(default_model: str, limit: float, output: int | None) -> RunBudget:
        return RunBudget(
            default_model,
            limit if max_budget_usd is None else max_budget_usd,
            default_shape.reserve_margin,
            output_allowance_tokens=output,
            explicit_limit=max_budget_usd is not None,
        )

    budget = one(
        GROUP_BY_ID[group].model,
        default_shape.max_budget_usd,
        default_shape.output_allowance_tokens,
    )
    if shape is PolicyShape.DIAGRAM:
        budget = replace(
            budget,
            principles={
                number: one(run.model, run.max_budget_usd, run.output_allowance_tokens)
                for number, run in PRINCIPLE_RUNS.items()
            },
        )
    return RunDefaults(default_shape.effort, budget)


def preflight_budget(
    settings: RunSettings,
    *,
    shape: PolicyShape | None = None,
    principle: str | None = None,
) -> RunBudget:
    """共通の起動前検査に、上流が役に割り当てる単価を渡す。"""
    budget = settings.budget
    if settings.has_spending_limit:
        return budget
    return codex_preflight_budget(budget, shape=shape, principle=principle)


def discovery_budget(group: GroupId, budget: RunBudget, *, has_spending_limit: bool) -> RunBudget:
    """発見役の分割と起動前検査に使う予算を選ぶ。"""
    if has_spending_limit or group is GroupId.MACRO:
        return budget
    if budget.explicit_limit:
        return codex_preflight_budget(budget, discovery_group=group)
    # 既定の上限では、基準単価で分割と見送りを決める。
    return (
        budget.reference
        or resolve_run_defaults(group, None, max_budget_usd=budget.max_budget_usd).budget
    )


def codex_preflight_budget(
    budget: RunBudget,
    *,
    shape: PolicyShape | None = None,
    principle: str | None = None,
    discovery_group: GroupId | None = None,
) -> RunBudget:
    """Codex の役のモデルで費用を数え、既定のときは基準の見送りも適用する。"""
    role = None if shape is None else role_of(shape)
    if principle is not None:
        role = PolicyRole.PRINCIPLE
    model = codex.model_for(role, principle, discovery_group=discovery_group)

    reference = budget.reference
    if shape is not None:
        reference = resolve_run_defaults(GroupId.MACRO, shape).budget
    if reference is not None and principle is not None:
        reference = reference.for_principle(principle)
    basis = reference or budget
    return replace(
        basis,
        model=model.name,
        max_budget_usd=budget.max_budget_usd if budget.explicit_limit else basis.max_budget_usd,
        reserve_margin=False,
        reference=reference,
        explicit_limit=budget.explicit_limit,
        price_launch=model.launch_price,
    )

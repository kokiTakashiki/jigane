"""群の見込み。発見役の見積もりに検証役の倍率を掛けた額を、すべての群で一つの定義で出す。

倍率は、選択したエージェントの回の記録から引く。
見積もり全体を走らせるのは組み立ての根（estimate と run の入口）で、ここでは走らせない。
"""

import math
from dataclasses import dataclass, replace
from enum import StrEnum
from statistics import mean
from typing import Any

from jigane.groups.definitions import LAST_ROUND_TRIP_OUTPUT_TOKENS, GroupId
from jigane.groups.policy_runs import PolicyShape
from jigane.llm_runs import claude, pricing
from jigane.llm_runs.adapter import AgentAdapter, LaunchPricing, PricedLaunch
from jigane.llm_runs.cost import LimitSubstitute, Unreported, total_by_source
from jigane.reviews.catalog import ARCHIVED_INCLUDE, ReviewSummary, list_review_summaries
from jigane.reviews.lifecycle import PullRequestOrigin, RangeOrigin, Review
from jigane.skills.estimate_result import EstimateCommon, SecurityEstimate
from jigane.skills.launch_prompts import LaunchInput, LaunchPrompt, launch_prompts
from jigane.skills.pipeline import ESTIMATE_COUNTING_VERSION, GroupRun, read_runs
from jigane.storage.agent_selection import Agent
from jigane.storage.store_format import OlderFormatError

# 見込みの組み立てを変えたら上げる。jigane estimate --json の expected.version
EXPECTATION_VERSION = 1
# 検証役を持たない群（方針）の倍率。1 を明示の値として持つ
NO_VERIFIER_MULTIPLIER = 1.0
# 回の記録に実額が無いときの検証役の倍率の仮置き。測定で後から決め直す
DEFAULT_VERIFIER_MULTIPLIER = 2.5


class VerifierMultiplierSource(StrEnum):
    NO_VERIFIER = "no_verifier"
    RUN_RECORDS = "run_records"
    DEFAULT = "default"


@dataclass(frozen=True)
class GroupExpectation:
    discovery_usd: float
    multiplier: float
    source: VerifierMultiplierSource

    @property
    def total_usd(self) -> float:
        return self.discovery_usd * self.multiplier

    def as_record(self) -> dict[str, Any]:
        return {
            "total_usd": self.total_usd,
            "version": EXPECTATION_VERSION,
            "discovery_estimate_usd": self.discovery_usd,
            "verifier_multiplier": self.multiplier,
            "verifier_multiplier_source": self.source.value,
        }


@dataclass(frozen=True)
class MeteredLaunches:
    expectation: GroupExpectation | None
    launches: tuple[tuple[LaunchPrompt, PricedLaunch], ...]
    pricing: LaunchPricing

    def has_stopped_launch(self, budget: claude.RunBudget, shape: PolicyShape | None) -> bool:
        return any(
            self.pricing.stops_launch(
                budget, price.prompt_bytes, shape, prompt.principle, prompt.discovery_group
            )
            for prompt, price in self.launches
        )


def _run_multiplier(run: GroupRun, agent: Agent) -> float | None:
    stamp = run.estimate_stamp
    if (
        stamp is None
        or stamp.counting_version != ESTIMATE_COUNTING_VERSION
        or stamp.agent != agent.value
        or not 0 < stamp.discovery_usd < math.inf
    ):
        return None
    # 前の回から引き継いだ失敗は、今回の見積もりに対する実額に入れない。
    costs = [
        *(item.record.cost for item in run.invocations or ()),
        *(failure.cost for failure in run.current_failures),
    ]
    if any(isinstance(cost, LimitSubstitute | Unreported) for cost in costs):
        return None
    ratio = total_by_source(costs).usd / stamp.discovery_usd
    return ratio if 0 < ratio < math.inf else None


def _repository_key(review: Review | ReviewSummary) -> tuple[str, str, str | None]:
    owner, repo = review.id.owner, review.id.repo
    if owner != "local" or isinstance(review.origin, PullRequestOrigin):
        return owner, repo, None
    # ローカル名は別のディレクトリでも重なりうる。範囲では保存した元の作業木を使う。
    origin = review.origin
    root = (
        origin.range.working_directory
        if isinstance(origin, RangeOrigin)
        else review.repository_root
    )
    return owner, repo, root


def _read_group_multiplier(review: Review, group: GroupId, agent: Agent) -> float | None:
    """同じリポジトリ・群・エージェントの回の記録から引く倍率の平均。

    現行版の刻印があり、今回の起動の額に上限での代用や未報告がない回を数える。
    前の回の失敗を含めず、今回の実額を発見役の見積もりで割る。
    runs.json は群ごとに最新の回だけを持つので、同じレビューに限ると標本が増えない。
    別のレビューの旧形式の記録は集計から外す。
    """
    ratios: list[float] = []
    repository = _repository_key(review)
    for summary in list_review_summaries(ARCHIVED_INCLUDE):
        if _repository_key(summary) != repository:
            continue
        try:
            runs = read_runs(summary.id.directory())
        except OlderFormatError:
            if summary.id == review.id:
                raise
            continue
        run = runs.get(group)
        if run is not None and (ratio := _run_multiplier(run, agent)) is not None:
            ratios.append(ratio)
    return mean(ratios) if ratios else None


def discovery_estimate_usd(
    estimate: EstimateCommon, basis: claude.RunBudget, *, mcp_count: int = 0
) -> float:
    """jigane estimate と同じ見積もりから出す、発見役の見積もり。

    設計書の形は出力と推論の分を含めた見込みを発見役の見積もりとして持つので、それを使う。
    """
    expected = estimate.expected_output()
    if expected is not None:
        return expected.total_usd
    if mcp_count and isinstance(estimate, SecurityEstimate):
        # 資料取得の入力と応答を、サーバーごとに最後の一往復と同じトークン数で見込む。
        extra = mcp_count * LAST_ROUND_TRIP_OUTPUT_TOKENS
        with_mcp = replace(
            basis, output_allowance_tokens=(basis.output_allowance_tokens or 0) + extra
        )
        return sum(
            with_mcp.launch_cost(basis.prompt_tokens(size) + extra).usd
            for size in estimate.prompt_bytes
        )
    cost = estimate.input_cost(basis)
    return 0.0 if cost is None else cost.cost.usd


def read_expectation(
    estimate: EstimateCommon,
    basis: claude.RunBudget,
    review: Review,
    group: GroupId,
    *,
    mcp_count: int = 0,
    agent: Agent = Agent.CLAUDE,
) -> GroupExpectation:
    """回の記録から倍率を引いて群の見込みを組む。組み立ての根で一度だけ呼ぶ。"""
    discovery_usd = discovery_estimate_usd(estimate, basis, mcp_count=mcp_count)
    return _group_expectation(
        discovery_usd, review, group, agent, has_verifier=estimate.has_verifier
    )


def _group_expectation(
    discovery_usd: float, review: Review, group: GroupId, agent: Agent, *, has_verifier: bool
) -> GroupExpectation:
    if not has_verifier:
        return GroupExpectation(
            discovery_usd, NO_VERIFIER_MULTIPLIER, VerifierMultiplierSource.NO_VERIFIER
        )
    if (from_records := _read_group_multiplier(review, group, agent)) is not None:
        return GroupExpectation(discovery_usd, from_records, VerifierMultiplierSource.RUN_RECORDS)
    return GroupExpectation(
        discovery_usd, DEFAULT_VERIFIER_MULTIPLIER, VerifierMultiplierSource.DEFAULT
    )


def plan_estimate(
    launch_input: LaunchInput,
    estimate: EstimateCommon,
    budget: claude.RunBudget,
    adapter: AgentAdapter,
    *,
    agent: Agent,
) -> GroupExpectation | MeteredLaunches:
    """同意、表示、記録に使う群見込みと、用意できる場合は起動ごとの単価を組む。"""
    review, group = launch_input.assembly.review, launch_input.group
    mcp_count = len(launch_input.mcp.servers)
    launch_pricing = adapter.launch_pricing(mcp_count)
    if launch_pricing is None:
        return read_expectation(estimate, budget, review, group, mcp_count=mcp_count, agent=agent)
    launches = tuple(
        (
            prompt,
            launch_pricing.price(
                prompt.size, prompt.policy_role, prompt.principle, prompt.discovery_group
            ),
        )
        for prompt in launch_prompts(launch_input)
    )
    expectation = None
    if launches:
        discovery_usd = sum(price.total_nanos for _, price in launches) / pricing.NANOS_PER_USD
        expectation = _group_expectation(
            discovery_usd, review, group, agent, has_verifier=estimate.has_verifier
        )
    return MeteredLaunches(expectation, launches, launch_pricing)

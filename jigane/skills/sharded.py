"""シャードに分けた群（実装、セキュリティ）の共通の実行器。

発見役の起動、並列化、失敗の集計、範囲外の除外、検証、番号付けとスキーマの検証、
`run_state` の組み立て、保存はここだけが持つ。群は `ShardedGroup` で違いだけを渡す。
"""

import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, assert_never

from pydantic import BaseModel, ValidationError

from jigane.design.division import division_text
from jigane.findings.discard import KEY_FROM_CONCERN, PassedConcern, ShardConcerns
from jigane.findings.records import (
    KEY_THEME,
    GroupResult,
    StoredFinding,
    ThemeUpdate,
    Triage,
    TriagedFinding,
    concerns_section,
    load_findings_state,
    passed_concerns,
    read_stored_state,
    triaged,
)
from jigane.git.protected_paths import protected_read_path, read_path_key
from jigane.groups.definitions import GROUP_BY_ID, MACRO, MICRO, GroupId
from jigane.judgment_map.micro_selection import MICRO_DELETION_EXPLANATION
from jigane.llm_runs import claude
from jigane.llm_runs.defaults import discovery_budget, resolve_run_defaults
from jigane.llm_runs.finding_model import RoleSpec
from jigane.llm_runs.launch_failure import (
    DISCOVERY_ROLE,
    DiscoveryLaunchFailed,
    Disposition,
    StoredInvocation,
)
from jigane.llm_runs.prompt_stamp import PromptStamp
from jigane.markdown.fence import one_line, path_bullets
from jigane.policy_materials.design_doc import (
    SECTION_DOCUMENT,
    SECTION_MAIN_DOCUMENT,
    SECTION_SELECTION,
    SECTION_STRUCTURE,
    attachment_sections,
)
from jigane.reviews.attachments import VersionDrift, drift_notice
from jigane.reviews.catalog import scope_files
from jigane.reviews.lifecycle import Review
from jigane.skills import (
    adversarial,
    bundle_disclosed,
    config_head,
    disclosed,
    discovery_errors,
    history,
    input_budget,
    macro,
    order,
    pipeline,
    policy_regex,
    scope,
    shard_material,
    shards,
    shared_rules,
)
from jigane.skills.assembly import AssemblyInput
from jigane.skills.deletion_references import Side
from jigane.skills.estimate_result import ShardedEstimate
from jigane.skills.mcp import NO_MCP, McpSelection
from jigane.skills.shards import Shard
from jigane.text.prompt_labels import MCP_AVAILABLE_LABEL

DIFF_INTRO = macro.DIFF_CHANGES_INTRO
FEATURE_INTRO = (
    "変更前は空。各ファイルの本文を `=== パス ===` の見出しの下に、"
    "バッククォートの柵で囲んで載せる。"
)
# 設計書の計画の導入文。受け持ちの表の行は群の名前で引き、文は群によらず同じ一か所に置く
DOCUMENT_SHARD_INTRO = (
    "設計書のレビューの設計書のシャードである。担当のファイルは設計書そのもので、"
    "本文は下の「設計書の資料」の節にある。受け持ちの表で{group}の行に当たる懸念のうち、"
    "設計書だけで決まるものを問う。根拠の位置は設計書の行にする。"
)
DESIGN_FILE_SHARD_INTRO = (
    "設計書のレビューのファイルのシャードである。担当のファイルは選んだコードの本文で、"
    "設計書の全文と、そのファイルを名指した節と候補にした理由は、下の「設計書の資料」の節にある。"
    "受け持ちの表で{group}の行に当たる懸念のうち、設計書とこのファイルを突き合わせて初めて"
    "分かるものだけを問う。設計書だけで決まる懸念は、設計書のシャードが問うので、ここでは問わない。"
    "根拠の位置は、設計書の行かこのファイルの行にする。"
)


@dataclass(frozen=True)
class Selection:
    """選別の段の結果。findings は区分の確定した指摘で、theme_update は保存へ渡す。

    records と run_state_extra は実行の記録へ足す。
    """

    findings: tuple[TriagedFinding, ...]
    theme_update: ThemeUpdate | None = None
    records: tuple[StoredInvocation, ...] = ()
    run_state_extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SelectContext:
    working_directory: Path
    settings: claude.RunSettings


# 引数は kept（検証を通った指摘）、直前までのテーマ番号、文脈。選別の段が区分を確定して返す
Select = Callable[[list[StoredFinding], int, SelectContext], Selection]


@dataclass(frozen=True)
class ShardedGroup:
    group: GroupId
    spec: RoleSpec
    tools: tuple[str, ...]
    select: Select
    allowed_mcp_tools: tuple[str, ...] = ()
    # 使う MCP。プロンプトに差し込み、実行の記録に残す
    mcp: McpSelection = NO_MCP

    @property
    def schema(self) -> dict[str, Any]:
        return self.spec.schema()

    @property
    def lenient_model(self) -> type[BaseModel]:
        return self.spec.lenient_model()


def discovery_spec(group: GroupId, *, require_references: bool = False) -> RoleSpec:
    """シャードごとの発見役の仕様。群ごとに違うのは観点の群と、根拠の参照を要るかだけ。"""
    return RoleSpec(
        group=group,
        require_references=require_references,
        require_scope_fields=True,
        allow_disclosed_at=True,
        model_written=adversarial.MODEL_WRITTEN,
    )


def withheld_notice(paths: tuple[str, ...]) -> str | None:
    """送らなかった秘密のファイルを知らせる文。無ければ None。"""
    if not paths:
        return None
    return (
        f"秘密のファイル名に当たるため、レビューの対象から除きました: {', '.join(paths)}。"
        "これらの本文はレビューされません"
    )


@dataclass(frozen=True)
class ShardedRun(pipeline.GroupRunResult[pipeline.ShardedGroupRun]):
    # 実行を止めないが利用者へ知らせる、保存した版との食い違い。出し方は呼び側（CLI）が決める
    drifts: tuple[VersionDrift, ...] = ()
    # 秘密のファイル名に当たるため、プロンプトに載せず送らなかったパス
    withheld: tuple[str, ...] = ()
    omissions: tuple[str, ...] = ()
    no_micro_targets: bool = False

    @property
    def notice(self) -> str | None:
        notices = [drift_notice(self.drifts), withheld_notice(self.withheld)]
        if self.omissions:
            notices.append("対象から除いたファイル: " + "、".join(self.omissions))
        if self.no_micro_targets:
            notices.append("実装のレビューの対象がないため、発見役は起動しませんでした")
        present = [notice for notice in notices if notice]
        return "\n".join(present) if present else None

    @property
    def failed_splits(self) -> int:
        return self.run_state.failed_splits or 0

    @property
    def failed_shards(self) -> int:
        return self.run_state.failed_shards


@dataclass(frozen=True)
class _ShardResult:
    shard_index: int
    discovered: tuple[dict[str, Any], ...] | None
    record: claude.InvocationRecord | None
    stamp: PromptStamp
    # 入力の見積もりで起動しなかったときの記録。起動したシャードは None
    stop: input_budget.BudgetStop | None = None
    # 発見役が失敗したときの理由。起動しなかったシャードと成功したシャードは None
    failure: DiscoveryLaunchFailed | None = None


def _evidence_paths(finding: TriagedFinding) -> set[str]:
    return {location["path"] for location in finding.finding.extra.get("evidence", [])}


def _document_sections(
    shard: shards.DesignDocumentShard | shards.DesignFileShard,
) -> list[tuple[str, str]]:
    """主の設計書の全文と、付属の文書。付属があるときは主の見出しを替えて見分ける。"""
    title = SECTION_MAIN_DOCUMENT if shard.attachments else SECTION_DOCUMENT
    return [(title, shard.document), *attachment_sections(shard.attachments)]


def _design_text(titled: list[tuple[str, str]]) -> str:
    body = "\n\n".join(f"#### {title}\n\n{text}" for title, text in titled)
    return f"\n\n### 設計書の資料\n\n{body}"


def _design_insert(shard: Shard) -> str:
    """雛形の `$design` に差し込む設計書の資料。設計書の計画以外は空。"""
    match shard:
        case shards.DesignDocumentShard():
            return _design_text(
                [
                    *_document_sections(shard),
                    (SECTION_STRUCTURE, shard.structure),
                    ("受け持ちの表", division_text()),
                ]
            )
        case shards.DesignFileShard():
            return _design_text(
                [
                    *_document_sections(shard),
                    ("受け持ちの表", division_text()),
                    (SECTION_SELECTION, shard.selection),
                ]
            )
        case shards.DiffShard() | shards.FullTextShard():
            return ""
        case _:
            assert_never(shard)


def _shard_receives(
    finding: TriagedFinding, shard: shards.DesignDocumentShard | shards.DesignFileShard
) -> bool:
    """設計書の計画で、懸念を受けるシャード。根拠のファイルを持つファイルのシャードだけが受ける。

    根拠がファイルのシャードのどれにも当たらない懸念は、設計書のシャードが受ける。
    """
    paths = _evidence_paths(finding)
    match shard:
        case shards.DesignFileShard():
            return bool(paths & set(shard.paths))
        case shards.DesignDocumentShard():
            return not paths & shard.covered
        case _:
            assert_never(shard)


def prompt_name_of(group: GroupId) -> str:
    """シャードに分ける群の雛形の名前。雛形の名前は群から一か所で引く。"""
    match group:
        case GroupId.MICRO:
            return "micro"
        case GroupId.SECURITY:
            return "security"
        case GroupId.MACRO:
            raise ValueError("方針の群はシャードに分けません")
        case _:
            assert_never(group)


def shard_concern_findings(group: GroupId, review: Review, shard: Shard) -> list[TriagedFinding]:
    """このシャードが受ける、方針の結果の指摘。懸念を渡さない群は空。

    プロンプトの節と実行の記録は、この一度の読み込みの結果から作る。
    """
    match group:
        case GroupId.MICRO:
            pass
        case GroupId.SECURITY:
            # セキュリティは方針の群から懸念を受け取らない。雛形に節の置き場も無い
            return []
        case GroupId.MACRO:
            raise ValueError("方針の群はシャードに分けません")
        case _:
            assert_never(group)
    macro_findings = list(load_findings_state(review.id.directory()).groups.get(MACRO, ()))
    match shard:
        case shards.DesignDocumentShard() | shards.DesignFileShard():
            macro_findings = [f for f in macro_findings if _shard_receives(f, shard)]
        case shards.DiffShard() | shards.FullTextShard():
            # 設計書の計画ではないので、懸念を振り分けるシャードの種類が無い。すべて受ける
            pass
        case _:
            assert_never(shard)
    return macro_findings


def _shard_intro(shard: Shard, group: GroupId) -> str:
    label = GROUP_BY_ID[group].label
    match shard:
        case shards.DiffShard():
            return DIFF_INTRO
        case shards.FullTextShard():
            return FEATURE_INTRO
        case shards.DesignDocumentShard():
            return DOCUMENT_SHARD_INTRO.format(group=label)
        case shards.DesignFileShard():
            return DESIGN_FILE_SHARD_INTRO.format(group=label)
        case _:
            assert_never(shard)


def _history_text(group: GroupId, assembly: AssemblyInput, shard: Shard) -> str:
    """前の回の実装の指摘のうち、担当のファイルに関わるものだけ。無ければ空。"""
    match group:
        case GroupId.MICRO:
            return history.shard_history_text(assembly, MICRO, shard.paths)
        case GroupId.SECURITY:
            # 雛形に節の置き場が無い。置き場があるのは実装のレビューだけ
            return history.NO_HISTORY_TEXT
        case GroupId.MACRO:
            raise ValueError("方針の群はシャードに分けません")
        case _:
            assert_never(group)


def mcp_note(mcp: McpSelection) -> str:
    """プロンプトの $mcp_note に差し込む、MCP の有無の説明。置き場の無い雛形では使われない。"""
    if mcp.servers:
        return (
            f"{MCP_AVAILABLE_LABEL.text}{', '.join(one_line(name) for name in mcp.names)}。"
            "選択した MCP で体系の項目を探して本文を取得し、"
            "確かめた識別子を references に書く。記憶だけで書かない。"
        )
    return (
        "MCP は渡されていない。体系の識別子は知識から書いてよいが、確かめられない項目は書かない。"
        "識別子を示せない指摘は出さない。"
    )


def mcp_guide_note(mcp: McpSelection) -> str:
    """プロンプトの $mcp_guide に差し込む、MCP の使い分けの節。無ければ空で、行も残さない。"""
    # load が全てに入れるか全て None にするので、一つでも None なら使い分けは渡されていない
    entries = [(server.name, server.use_for) for server in mcp.servers]
    if not entries or any(use_for is None for _, use_for in entries):
        return ""
    # read_guide が use_for を改行の無い一行に限るので、残る制御文字だけを見える形にすれば足りる
    lines = "\n".join(
        f"- {one_line(name)}: {one_line(use_for)}"
        for name, use_for in entries
        if use_for is not None
    )
    return f"\n\n### MCP の使い分け\n\n{lines}"


def _one_line_concerns(concerns: ShardConcerns) -> ShardConcerns:
    """プロンプトに並べる懸念の文だけを一行にする。runs.json へ記録する値は変えない。"""
    return replace(
        concerns,
        passed=tuple(replace(item, text=one_line(item.text)) for item in concerns.passed),
    )


def shard_concerns(group: GroupId, review: Review, shard: Shard) -> ShardConcerns:
    """このシャードに渡す懸念。findings.json を読み、渡す懸念を選ぶ。"""
    return passed_concerns(shard_concern_findings(group, review, shard))


def build_shard_prompt(
    group: GroupId,
    assembly: AssemblyInput,
    shard: Shard,
    number: int,
    total: int,
    *,
    concerns: ShardConcerns,
    mcp: McpSelection = NO_MCP,
) -> str:
    """concerns はこのシャードに渡す懸念。shard_concerns が一度だけ組み立てた値を受ける。"""
    review = assembly.review
    prompt_name = prompt_name_of(group)
    common = adversarial.common_prompt()
    ordered = sorted(shard.units, key=lambda unit: unit.path)
    content = "\n".join(unit.text for unit in ordered)
    intro = _shard_intro(shard, group)
    match shard:
        case shards.DiffShard():
            heads = config_head.config_heads_section(
                Path(review.repository_root),
                {unit.path for unit in shard.units if unit.deletion_side is not Side.OLD},
            )
            if heads:
                content += "\n" + heads
        case shards.FullTextShard() | shards.DesignFileShard() | shards.DesignDocumentShard():
            # 全文と設計書のシャードは、ファイルを冒頭ごと渡している。冒頭を欠くのは差分だけ
            pass
        case _:
            assert_never(shard)
    return adversarial.load_prompt(prompt_name).substitute(
        common=common,
        **shared_rules.values_for(prompt_name),
        mode=review.mode,
        shard_number=number,
        shard_total=total,
        shard_files=path_bullets(shard.paths),
        shard_intro=intro,
        shard_content=content,
        shard_checks=policy_regex.shard_checks(prompt_name, review, shard.paths),
        design=_design_insert(shard),
        macro_concerns=concerns_section(_one_line_concerns(concerns)),
        history=_history_text(group, assembly, shard),
        mcp_note=mcp_note(mcp),
        mcp_guide=mcp_guide_note(mcp),
    )


def build_shard_prompts(
    group: GroupId,
    assembly: AssemblyInput,
    shard_list: Sequence[Shard],
    concern_list: list[ShardConcerns],
    mcp: McpSelection,
) -> list[str]:
    """シャードごとの発見役のプロンプト。実行と見積もりが同じ組み立てを使うための入口。"""
    total = len(shard_list)
    return [
        build_shard_prompt(
            group, assembly, shard, index + 1, total, concerns=concern_list[index], mcp=mcp
        )
        for index, shard in enumerate(shard_list)
    ]


@dataclass(frozen=True)
class PlannedShards:
    """シャードの計画と、実行と見積もりが同じに使うプロンプトと懸念。"""

    plan: shards.ShardPlan
    concerns: tuple[ShardConcerns, ...]
    prompts: tuple[str, ...]
    # 既定の数に達し、MAX_GROWN_SHARDS まで増やしてもどれかのプロンプトが止まるか。
    # 単位が少なくて増やせない差分では偽のまま、収まるシャードだけを走らせる
    grown_unfit: bool = False


def _any_prompt_stops(prompts: Sequence[str], budget: claude.RunBudget) -> bool:
    return any(
        budget.input_stops_run(budget.prompt_tokens(len(prompt.encode("utf-8"))))
        for prompt in prompts
    )


def plan_shards(
    assembly: AssemblyInput,
    group: GroupId,
    mcp: McpSelection,
    budget: claude.RunBudget | None,
) -> PlannedShards:
    """シャードの数を決める唯一の置き場。実行、見積もり、同意の文の回数はこの結果を使う。

    既定の MAX_SHARDS 個のプロンプトがどれも止まらなければ、そのまま使う。
    既定の数に達していて止まるときだけ、MAX_GROWN_SHARDS まで 1 つずつ増やし、
    どのプロンプトも止まらない最小の数を選ぶ。budget が None なら増やさない。
    """
    review = assembly.review
    diff_micro = group is GroupId.MICRO and review.is_diff

    def make_plan() -> PlannedShards:
        initial = shards.build_plan(review, group, include_deletions=diff_micro)

        def planned(limit: int) -> PlannedShards:
            if limit == shards.MAX_SHARDS:
                plan = initial
            elif diff_micro:
                # 旧木の参照を探し直さず、同じ単位を分け直す。
                plan = replace(
                    initial,
                    shards=tuple(
                        shards.assign_shards(list(initial.units), shards.DiffShard, limit)
                    ),
                )
            else:
                plan = shards.build_plan(review, group, limit)
            concern_list = [shard_concerns(group, review, shard) for shard in plan.shards]
            prompts = tuple(build_shard_prompts(group, assembly, plan.shards, concern_list, mcp))
            return PlannedShards(plan, tuple(concern_list), prompts)

        def stops(candidate: PlannedShards) -> bool:
            return budget is not None and _any_prompt_stops(candidate.prompts, budget)

        return _grow_shard_plan(planned, stops)

    if diff_micro:
        # 同意と実行の間でも、同じ資料とプロンプトを使う。
        return assembly.remember(
            (plan_shards, mcp, budget, bool(budget and budget.explicit_limit)), make_plan
        )
    return make_plan()


def _grow_shard_plan(
    planned: Callable[[int], PlannedShards], stops: Callable[[PlannedShards], bool]
) -> PlannedShards:
    result = planned(shards.MAX_SHARDS)
    if not stops(result) or len(result.plan.shards) < shards.MAX_SHARDS:
        # 既定の数に達していなければ、単位が少なく、増やしても分けられない
        return result
    for limit in range(shards.MAX_SHARDS + 1, shards.MAX_GROWN_SHARDS + 1):
        grown = planned(limit)
        if not stops(grown):
            return grown
        result = grown
    return replace(result, grown_unfit=True)


def estimate_sharded[E: ShardedEstimate](
    estimate_type: type[E],
    assembly: AssemblyInput,
    group: GroupId,
    note: str,
    mcp: McpSelection = NO_MCP,
    budget: claude.RunBudget | None = None,
) -> E:
    """シャードを持つ群の見積もり。数とプロンプトは実行と同じ plan_shards で求める。"""
    review = assembly.review
    planned = plan_shards(assembly, group, mcp, budget)
    plan = planned.plan
    if plan.removal_without_targets is not None:
        note += f"\n警告: {MICRO_DELETION_EXPLANATION.text}"
    prompts = planned.prompts
    sizes = [shard.size for shard in plan.shards]
    # 見積もりの課金の式は、実行前の検査と同じ組から引く。組が渡されない呼び出しは群の既定
    tokens_basis = budget or resolve_run_defaults(group, None).budget
    return estimate_type(
        discovery_input_tokens=tokens_basis.prompt_tokens(sum(sizes)),
        past_run=pipeline.past_run(review, group),
        note=note,
        policy_notice=order.policy_notice(review),
        target_files=len(plan.target_paths),
        shard_bytes=tuple(sizes),
        prompt_bytes=tuple(len(prompt.encode("utf-8")) for prompt in prompts),
    )


UNFIT_GUIDE = (
    f"。シャードを {shards.MAX_GROWN_SHARDS} 個まで増やしても、1 回の起動の上限に収まりません"
    "（1 ファイルが大きいときは増やしても分けられません）。"
    "差分を分けて範囲を狭めるか、--max-budget-usd-per-call で上限を上げてください"
)


def _discovery_failure(index: int, kind: claude.FailureKind, reason: str) -> DiscoveryLaunchFailed:
    # 発見役は走らせ直さない。一時の失敗でも 1 回で打ち切る
    return DiscoveryLaunchFailed(index, DISCOVERY_ROLE, kind, reason, 1, Disposition.NOT_RERUN)


def _all_discoveries_failed(
    group: GroupId,
    failed: list[_ShardResult],
    stops: list[input_budget.BudgetStop],
    *,
    grown_unfit: bool,
) -> discovery_errors.DiscoveryError:
    message = f"全 {len(failed)} シャードの発見役が失敗しました"
    error: discovery_errors.DiscoveryError
    if stops:
        # 全シャードが同じ上限で止まるので、一つめの理由を添える。
        error = discovery_errors.InputBudgetError(
            group,
            f"{message}（{len(stops)} 個は起動しませんでした）。"
            + stops[0].message()
            + (UNFIT_GUIDE if grown_unfit else ""),
            stops[0],
        )
    else:
        error = discovery_errors.DiscoveryError(group, message)
    # 全件失敗の経路でも、MCP 中継が組み立てた固定の理由を知らせる。
    for reason in dict.fromkeys(
        shard.failure.reason
        for shard in failed
        if shard.failure is not None and shard.failure.kind is claude.FailureKind.MCP_RESPONSE
    ):
        error.add_note(reason)
    return error


def _discover_shard(
    spec: ShardedGroup,
    review: Review,
    prompt: str,
    index: int,
    settings: claude.RunSettings,
    discovery_settings: claude.RunSettings,
) -> _ShardResult:
    stamp = adversarial.stamp_prompt(prompt_name_of(spec.group), prompt)
    check = input_budget.check_input_budget(
        prompt, discovery_settings, role=DISCOVERY_ROLE, index=index
    )
    if check.stop is not None:
        return _ShardResult(index, None, None, stamp, check.stop)
    try:
        invocation = settings.invocation(
            prompt=prompt,
            json_schema=spec.schema,
            working_directory=Path(review.repository_root),
            tools=spec.tools,
            mcp_configs=spec.mcp.config_paths,
            mcp_server_names=spec.mcp.names if spec.mcp.config_paths else (),
            allowed_mcp_tools=spec.allowed_mcp_tools,
        )
        result = settings.invoke(replace(invocation, discovery_group=spec.group))
        validated = spec.lenient_model.model_validate(result.structured_output or {})
        # 下流は辞書を前提にする。MISSING の欄は辞書に戻すとキーが無くなる。
        checked = validated.model_dump(mode="json")
        discovery_errors.require_review_output(result.record, checked["findings"])
    except claude.ClaudeInvocationError as error:
        failure = _discovery_failure(index, error.kind, str(error))
        return _ShardResult(
            index,
            None,
            error.record,
            stamp,
            failure=failure,
        )
    except ValidationError as error:
        first = error.errors()[0]
        location = ".".join(str(part) for part in first["loc"])
        failure = _discovery_failure(
            index,
            claude.FailureKind.BAD_OUTPUT,
            f"出力が schema に合いません: {location}: {first['msg']}",
        )
        return _ShardResult(index, None, result.record, stamp, failure=failure)
    return _ShardResult(index, tuple(checked["findings"]), result.record, stamp)


def _in_scope(finding: dict[str, Any], paths: set[str]) -> bool:
    return any(location["path"] in paths for location in finding["evidence"])


def _drop_unsent_concern(
    finding: dict[str, Any], sent: tuple[PassedConcern, ...], shard_number: int
) -> dict[str, Any]:
    """そのシャードで渡していない番号の from_concern を落とす。"""
    claimed = finding.get(KEY_FROM_CONCERN)
    if claimed is None or claimed in (concern.id for concern in sent):
        return finding
    return pipeline.without_from_concern(
        finding, f"シャード {shard_number} の指摘が、渡していない懸念 {claimed} を書きました"
    )


def _finder_keys(schema: dict[str, Any]) -> frozenset[str]:
    """発見役に見せたスキーマが、指摘に許す鍵。"""
    return frozenset(schema["properties"]["findings"]["items"]["properties"])


def _model_written_only(finding: dict[str, Any], finder_keys: frozenset[str]) -> dict[str, Any]:
    """発見役に見せたスキーマの鍵だけを残す。

    保存の形の欄（nit_reason、triage_reason、out_of_scope など）は、ここで落とす。
    発見役の出力から保存の形へ入る境はここだけで、nit_reason は disclosed_as_nit が作る。
    """
    return {key: value for key, value in finding.items() if key in finder_keys}


@dataclass(frozen=True)
class _Candidate:
    finding: dict[str, Any]
    evidence: shard_material.DeletionEvidence | None


def _prepare(
    results: list[_ShardResult],
    plan: shards.ShardPlan,
    working_directory: Path,
    drops: pipeline.DropCounts,
    sent_concerns: list[tuple[PassedConcern, ...]],
    *,
    finder_keys: frozenset[str],
) -> tuple[list[_Candidate], int]:
    candidates: list[_Candidate] = []
    outside = 0
    deletions = shard_material.deletion_paths(plan.units, working_directory)
    excluded = {
        read_path_key(path)
        for pair in plan.excluded_pairs
        for path in (pair.old_path, pair.new_path)
        if path is not None
    }
    for result in results:
        if result.discovered is None:
            continue
        shard = plan.shards[result.shard_index]
        paths = shards.scope_paths(shard)
        evidence = (
            shard_material.deletion_evidence(shard.units, working_directory, deletions)
            if deletions
            else None
        )
        prepared = pipeline.prepare_candidates(
            [_model_written_only(finding, finder_keys) for finding in result.discovered],
            working_directory,
            has_bot_findings=False,
            drops=drops,
        )
        for finding in map(disclosed.disclosed_as_nit, prepared):
            locations = finding["evidence"]
            deletion_evidence = evidence if evidence and evidence.applies(locations) else None
            if not _in_scope(finding, paths) or any(
                read_path_key(location["path"]) in excluded
                or (deletion_evidence is not None and protected_read_path(location["path"]))
                for location in locations
            ):
                outside += 1
                continue
            candidates.append(
                _Candidate(
                    _drop_unsent_concern(
                        finding, sent_concerns[result.shard_index], result.shard_index + 1
                    ),
                    deletion_evidence,
                )
            )
    return candidates, outside


@dataclass
class _CandidateSplit:
    to_verify: list[dict[str, Any]] = field(default_factory=list)
    nits: list[dict[str, Any]] = field(default_factory=list)
    out_of_scope: list[dict[str, Any]] = field(default_factory=list)
    dropped: int = 0
    evidence_by_candidate: dict[int, shard_material.DeletionEvidence] = field(default_factory=dict)

    def evidence_for(self, candidate: dict[str, Any]) -> shard_material.DeletionEvidence | None:
        return self.evidence_by_candidate.get(id(candidate))


def _split_candidates(candidates: list[_Candidate], review_scope: set[str]) -> _CandidateSplit:
    """範囲外と nit は検証を省く。削除の根拠はどちらも担当の提示行を要る。"""
    result = _CandidateSplit()
    for item in candidates:
        finding, evidence = item.finding, item.evidence
        scoped = scope.classify(finding, review_scope)
        if isinstance(scoped, scope.InScope) and finding["severity"] != "nit":
            result.to_verify.append(scoped.candidate)
            if evidence is not None:
                # 内容が同じ候補でも、発見したシャードの根拠だけを使う。
                result.evidence_by_candidate[id(scoped.candidate)] = evidence
        elif evidence is not None and not evidence.excerpts(finding["evidence"]):
            result.dropped += 1
        elif isinstance(scoped, scope.OutOfScope):
            result.out_of_scope.append(scoped.shaped())
        else:
            result.nits.append(scoped.candidate)
    return result


def _changes_with_config_heads(
    review: Review, plan: shards.ShardPlan, changes: adversarial.VerificationChanges | None = None
) -> adversarial.VerificationChanges:
    """検証役に渡す変更の節。差分の計画では、設定ファイルの冒頭の設定を添える。"""
    if plan.kind is not shards.ShardPlanKind.DIFF:
        # 全文と設計書の計画は改名の組を持たず、ファイルを冒頭ごと渡している
        return adversarial.VerificationChanges(macro.changes_prompt_text(review), frozenset())
    if changes is None:
        changes = _diff_verification_changes(review, plan)
    heads = config_head.config_heads_section(
        Path(review.repository_root),
        {unit.path for unit in plan.units if unit.deletion_side is not Side.OLD},
    )
    return replace(changes, text=f"{changes.text}\n\n{heads}") if heads else changes


def _static_changes(shard_list: Sequence[Shard], candidates: list[dict[str, Any]]) -> str:
    """候補を検証するため、発見時に組み立てた資料から根拠のファイルを選ぶ。"""
    paths = {location["path"] for candidate in candidates for location in candidate["evidence"]}
    texts = [
        text
        for shard in shard_list
        if paths & shards.scope_paths(shard)
        for text in (
            *[unit.text for unit in shard.units if unit.path in paths],
            _design_insert(shard),
        )
        if text
    ]
    return "\n\n".join(dict.fromkeys(texts))


type VerificationBody = adversarial.VerificationChanges | Callable[[list[dict[str, Any]]], str]


def _diff_verification_changes(
    review: Review, plan: shards.ShardPlan
) -> adversarial.VerificationChanges:
    if plan.excluded_pairs:
        return macro.verifier_changes(review, excluded_pairs=plan.excluded_pairs)
    return macro.verifier_changes(review)


def _static_verification_inputs(
    review: Review,
    plan: shards.ShardPlan,
    group: GroupId,
    settings: claude.RunSettings,
    changes: adversarial.VerificationChanges | None,
) -> tuple[VerificationBody, shard_material.EvidenceLines | None] | None:
    if not plan.shards or (settings.allow_tools and not settings.static_verification):
        return None
    if plan.kind is not shards.ShardPlanKind.DIFF:
        return lambda candidates: _static_changes(plan.shards, candidates), None
    try:
        changes = _changes_with_config_heads(review, plan, changes)
        return changes, shard_material.presented_lines(plan.units, changes.text)
    except ValueError as error:
        raise discovery_errors.DiscoveryError(group, str(error)) from error


def _scoped_diff_inputs(
    review: Review, plan: shards.ShardPlan, group: GroupId, settings: claude.RunSettings
) -> tuple[claude.RunSettings, adversarial.VerificationChanges | None]:
    if not (plan.shards and settings.allow_tools and plan.kind is shards.ShardPlanKind.DIFF):
        return settings, None
    # 起動時の拒否と判定役の抜粋は、同じ差分の除外結果を使う。
    try:
        changes = _diff_verification_changes(review, plan)
    except ValueError as error:
        raise discovery_errors.DiscoveryError(group, str(error)) from error
    return replace(
        settings, denied_read_paths=settings.denied_read_paths | changes.excluded_excerpt_paths
    ), changes


def run_sharded(
    spec: ShardedGroup,
    assembly: AssemblyInput,
    settings: claude.RunSettings,
) -> ShardedRun:
    """assembly の履歴は縁が読んだ値で、資料の組み立てで読み直さない。"""
    review = assembly.review
    started = time.monotonic()
    working_directory = Path(review.repository_root)
    # 起動に USD 上限を渡せない場合も、発見の見送りには共通の上限を使う。
    discovery_settings = replace(
        settings,
        budget=discovery_budget(
            spec.group, settings.budget, has_spending_limit=settings.has_spending_limit
        ),
        has_spending_limit=True,
    )
    planned = plan_shards(assembly, spec.group, spec.mcp, discovery_settings.budget)
    plan = planned.plan
    shard_list = plan.shards
    total = len(shard_list)
    if planned.grown_unfit:
        # 増やしても収まらない差分は、一部のシャードだけでも、費用を使う前に見送る
        for index, prompt in enumerate(planned.prompts):
            check = input_budget.check_input_budget(
                prompt, discovery_settings, role=DISCOVERY_ROLE, index=index
            )
            if check.stop is not None:
                raise discovery_errors.InputBudgetError(
                    spec.group, check.stop.message() + UNFIT_GUIDE, check.stop
                )

    settings, live_changes = _scoped_diff_inputs(review, plan, spec.group, settings)
    static_verification = _static_verification_inputs(
        review, plan, spec.group, settings, live_changes
    )
    sent_concerns = [item.passed for item in planned.concerns]
    results: list[_ShardResult] = []
    if total:
        with ThreadPoolExecutor(max_workers=shards.MAX_SHARDS) as pool:
            futures = [
                pool.submit(
                    _discover_shard, spec, review, prompt, index, settings, discovery_settings
                )
                for index, prompt in enumerate(planned.prompts)
            ]
            results = [future.result() for future in futures]
    # 選択した MCP は発見役だけに渡す。
    settings = replace(settings, reference_mcp=())
    failed = [r for r in results if r.discovered is None]
    stops = [r.stop for r in results if r.stop is not None]
    all_failed = total > 0 and len(failed) == total
    if all_failed and not any(
        shard.failure is not None and shard.failure.kind is claude.FailureKind.SHORT_EMPTY_OUTPUT
        for shard in failed
    ):
        raise _all_discoveries_failed(spec.group, failed, stops, grown_unfit=planned.grown_unfit)

    drops = pipeline.DropCounts()
    candidates, outside = _prepare(
        results,
        plan,
        working_directory,
        drops,
        sent_concerns,
        finder_keys=_finder_keys(spec.schema),
    )
    # nit は検証の費用に見合わない（実装のレビューの指摘の 66% が nit）ので、検証役を起動せず
    # nit のまま示す。adjudication が None なのは「検証していない」の値で、方針の群と同じ。
    # 範囲外の指摘も検証役にかけない。方針の群は検証を行わず、
    # 範囲外は直す前に人が判断する印なので、
    # 検証の費用に見合わない。adjudication が None の範囲外のまま示す。
    split = _split_candidates(candidates, scope_files(review))

    changes, presented_lines = static_verification or (
        _changes_with_config_heads(review, plan, live_changes) if split.to_verify else "",
        None,
    )

    outcome = adversarial.verify(
        split.to_verify,
        group=spec.group,
        changes=changes,
        working_directory=working_directory,
        settings=settings,
        presented_lines=presented_lines,
        deletion_evidence_for=split.evidence_for,
    )

    kept = pipeline.keep_valid(
        review,
        [
            *(pipeline.ValidatedCandidate(v.candidate, v.adjudication) for v in outcome.findings),
            *(pipeline.ValidatedCandidate(c, None) for c in split.nits),
            *(pipeline.ValidatedCandidate(c, None) for c in split.out_of_scope),
        ],
        drops,
        lambda candidate: {
            **candidate,
            "group": spec.group,
            KEY_THEME: None,
            "triage": None,
        },
    )
    # 選別の前に置く。テーマに束ねる段は nit を一つの束にするだけで、同じ限界は見分けないため
    bundled = bundle_disclosed.bundle_disclosed(
        kept, working_directory=working_directory, settings=settings
    )
    selection = spec.select(
        list(bundled.findings),
        read_stored_state(review.id.directory()).last_theme_number,
        SelectContext(working_directory, settings),
    )

    # 判定の付かなかった候補は、選別に通さず未検証の指摘として F 番号を振って残す。
    # 重さが nit の候補は検証にかけないので、ここには入らない
    unverified_findings = [
        triaged(spec.group, finding)
        for finding in pipeline.keep_valid(
            review,
            [pipeline.ValidatedCandidate(u.candidate, None) for u in outcome.unverified],
            drops,
            lambda candidate: {
                **candidate,
                "group": spec.group,
                KEY_THEME: None,
                "triage": Triage.UNVERIFIED.value,
            },
        )
    ]

    failed_indexes = {r.shard_index for r in failed}
    incomplete_paths = {unit.path for i in failed_indexes for unit in shard_list[i].units}
    reviewed_files = len(plan.target_paths - incomplete_paths)
    records = [
        pipeline.stored_invocation(
            DISCOVERY_ROLE,
            r.shard_index,
            r.record,
            r.stamp,
            concerns=planned.concerns[r.shard_index],
        )
        for r in results
        if r.record is not None
    ]
    head = pipeline.run_state_head(
        pipeline.ShardedGroupRun,
        settings=settings,
        invocations=[
            *records,
            *(
                pipeline.stored_invocation(
                    item.role, item.split_index, item.record, item.stamp, item.rerun
                )
                for item in outcome.invocations
            ),
            *selection.records,
            *([] if isinstance(bundled, bundle_disclosed.TooFewTargets) else [bundled.record]),
        ],
        discovered=sum(len(r.discovered or []) for r in results),
        drops=drops,
        elapsed_s=time.monotonic() - started,
    )
    run_state = replace(
        head,
        others={
            **selection.run_state_extra,
            **(
                {}
                if isinstance(bundled, bundle_disclosed.TooFewTargets)
                else {"disclosed_bundling": bundled.to_dict()}
            ),
        },
        dropped_outside_shard=outside + split.dropped,
        failed_splits=outcome.failed_splits,
        launch_failures=(
            *(r.failure for r in failed if r.failure is not None),
            *outcome.failures,
        ),
        unverified_candidates=outcome.unverified_candidates,
        mcp=pipeline.McpRecord(spec.mcp.names),
        shards=total,
        succeeded_shards=total - len(failed),
        target_files=len(plan.target_paths),
        reviewed_files=reviewed_files,
        budget_stops=(
            *(stop.stored() for stop in stops),
            *outcome.budget_stops,
        ),
    )
    findings = (*selection.findings, *unverified_findings)
    # 全シャードが失敗した回の前の保存結果は、従来どおり空の結果で置き換えない。
    if not all_failed:
        pipeline.save_run(
            review, GroupResult(findings, selection.theme_update), run_state, spec.group
        )
    return ShardedRun(
        findings,
        run_state,
        plan.drifts,
        plan.withheld,
        plan.omissions,
        no_micro_targets=spec.group is GroupId.MICRO and review.is_diff and not plan.units,
    )

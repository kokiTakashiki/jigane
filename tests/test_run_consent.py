import dataclasses
import io
import json
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from fakes import RECORD, MacroFake, MicroFake

from jigane.commands import build_parser, context, main
from jigane.commands.consent import GroupBreakdown, LaunchPlan, consent_text, launch_plan
from jigane.commands.exit_codes import EXIT_INCOMPLETE_COVERAGE, EXIT_OK
from jigane.commands.public_urls import terms_urls
from jigane.commands.subcommands import run as run_command
from jigane.commands.subcommands.run import (
    ShardedGroupResult,
    print_group_result,
    run_group,
    run_review,
)
from jigane.findings.records import HISTORY_FILE
from jigane.groups.definitions import GROUP_BY_ID, MACRO, MICRO, SECURITY, Effort, GroupId
from jigane.llm_runs import claude, codex, codex_account
from jigane.reviews.catalog import load_review
from jigane.reviews.lifecycle import create_feature_review
from jigane.reviews.resolution import resolve_review
from jigane.skills import macro, macro_principles_run, policy_principles
from jigane.skills.assembly import AssemblyInput
from jigane.skills.estimator import estimate_of
from jigane.skills.group_expectation import GroupExpectation, VerifierMultiplierSource
from jigane.skills.launch_prompts import LaunchInput
from jigane.skills.mcp import McpSelection, McpServer
from jigane.storage.agent_selection import Agent, save_agent

pytestmark = pytest.mark.usefixtures("selected_agent")


SKIPPING_OPTIONS = ("--yes", "--force", "--no-confirm", "--assume-yes", "-y", "-f")


@pytest.fixture
def review_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n" * 50, encoding="utf-8")
    monkeypatch.chdir(root)
    return str(create_feature_review(root, ["src"], name="consent").id)


def _ask(answers: list[str], prompts: list[str]) -> Callable[[str], str]:
    def read(prompt: str) -> str:
        prompts.append(prompt)
        return answers.pop(0)

    return read


@pytest.mark.parametrize("answer", ["n", "", "no", "yes please"])
def test_refusal_never_invokes(review_name: str, answer: str) -> None:
    fake = MicroFake({1: []})
    prompts: list[str] = []
    code = main(
        ["run", review_name, "micro"],
        invoke=fake,
        is_terminal=lambda: True,
        read_answer=_ask([answer], prompts),
    )
    assert code != EXIT_OK
    assert fake.calls == []
    assert len(prompts) == 1


def test_non_terminal_fails_without_asking(
    review_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = MicroFake({1: []})

    def forbidden(prompt: str) -> str:
        raise AssertionError(prompt)

    code = main(
        ["run", review_name, "micro"],
        invoke=fake,
        is_terminal=lambda: False,
        read_answer=forbidden,
    )
    assert code != EXIT_OK
    assert fake.calls == []
    assert "端末から実行してください" in capsys.readouterr().err


@pytest.mark.parametrize("answer", ["y", "Y", "yes", "YES"])
def test_consent_invokes(
    review_name: str, answer: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = MicroFake({1: []})
    code = main(
        ["run", review_name, "micro"],
        invoke=fake,
        is_terminal=lambda: True,
        read_answer=_ask([answer], []),
    )
    assert code == EXIT_OK
    assert fake.calls != []
    err = capsys.readouterr().err
    assert "起動の回数" in err
    assert "USD" in err
    assert "検証役の回数に上限はありません" in err
    assert "少なくとも 1 回" in err
    assert "発見役: 1 回 × 1 回の目安 0.5 USD = 0.5 USD" in err
    assert "超えることがあります" in err


@pytest.mark.parametrize(
    ("agent", "tier", "managed"),
    [
        (Agent.CLAUDE, "team", True),
        (Agent.CLAUDE, "enterprise", True),
        (Agent.CLAUDE, "max", False),
        (Agent.CLAUDE, "unknown", False),
        (Agent.CODEX, "business", True),
        (Agent.CODEX, "enterprise", True),
        (Agent.CODEX, "pro", False),
    ],
)
def test_managed_hook_notice_precedes_consent(
    review_name: str,
    agent: Agent,
    tier: str,
    *,
    managed: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    save_agent(agent)
    calls: list[claude.Invocation] = []

    def fake(invocation: claude.Invocation) -> claude.InvocationResult:
        calls.append(invocation)
        return claude.InvocationResult({"findings": []}, RECORD)

    status = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": tier})

    def claude_status(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[1:] == ["--restricted", "auth", "status"]
        assert kwargs["input"] == ""
        return subprocess.CompletedProcess(args, 0, stdout=status)

    monkeypatch.setattr(claude, "run_claude_resolved", claude_status)
    monkeypatch.setattr(codex, "platform_supported", lambda: True)
    monkeypatch.setattr(codex, "_check_login_home", lambda _env: None)
    monkeypatch.setattr(
        codex_account, "read_account", lambda *_: {"type": "chatgpt", "planType": tier}
    )
    monkeypatch.setattr(claude if agent == Agent.CLAUDE else codex, "run", fake)

    def accept(_prompt: str) -> str:
        assert not calls
        shown = capsys.readouterr().err
        assert ("組織の管理者が配ったフック" in shown) is managed
        assert ("その送信先は、この表示では確認できません。" in shown) is managed
        return "yes"

    assert (
        main(["run", review_name, "micro"], is_terminal=lambda: True, read_answer=accept)
        == EXIT_OK
    )
    assert calls


def test_run_has_no_option_to_skip_confirmation() -> None:
    help_text = build_parser().parse_args(["run", "x", "micro"])
    assert not set(SKIPPING_OPTIONS) & set(vars(help_text))
    for option in SKIPPING_OPTIONS:
        with pytest.raises(SystemExit):
            build_parser().parse_args(["run", "x", "micro", option])


def _failure_of_run(
    review_name: str,
    capsys: pytest.CaptureFixture[str],
    *,
    terminal: bool,
    answer: str,
) -> tuple[dict[str, str], str]:
    def read(_prompt: str) -> str:
        return answer

    code = main(
        ["run", review_name, "micro", "--json"],
        invoke=MicroFake({1: []}),
        is_terminal=lambda: terminal,
        read_answer=read,
    )
    assert code != EXIT_OK
    captured = capsys.readouterr()
    return json.loads(captured.out)["error"], captured.err


def test_declined_is_not_reported_as_invalid_input(
    review_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    error, err = _failure_of_run(review_name, capsys, terminal=True, answer="n")
    assert error["kind"] == "consent_declined"
    assert error["title"] == "実行しませんでした"
    assert error["action"] == "実行するなら、もう一度実行して確認に y と答えてください"
    assert "同意が得られなかった" in err
    assert "値を直して" not in err


def test_non_terminal_is_not_reported_as_invalid_input(
    review_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    error, err = _failure_of_run(review_name, capsys, terminal=False, answer="y")
    assert error["kind"] == "consent_unavailable"
    assert error["action"] == "端末から jigane run を実行してください"
    assert "端末から実行してください" in err


@pytest.mark.parametrize("effort", [None, Effort.HIGH])
def test_run_review_runs_without_consent(review_name: str, effort: Effort | None) -> None:
    fake = MicroFake({1: []})
    assert run_review(review_name, MICRO, invoke=fake, effort=effort) == EXIT_OK
    assert fake.calls != []
    assert all(call.effort is effort for call in fake.calls)


class _StoppedError(Exception):
    def __init__(self, settings: claude.RunSettings) -> None:
        super().__init__("stopped")
        self.settings = settings


@pytest.mark.parametrize("group", [MICRO, MACRO, SECURITY])
def test_run_review_passes_the_group_default_model(
    review_name: str, group: GroupId, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stop(
        _assembly: object,
        settings: claude.RunSettings,
        *,
        plan: object = None,  # noqa: ARG001 - 本物の run_group が受けるキーワード引数。呼ぶ側が渡しても通すため名前を変えない
    ) -> None:
        raise _StoppedError(settings)

    monkeypatch.setattr(run_command, "run_group", stop)
    with pytest.raises(_StoppedError) as stopped:
        run_command.run_review(review_name, group, invoke=MicroFake({1: []}))
    assert stopped.value.settings.budget.model == GROUP_BY_ID[group].model


def _micro_settings(invoke: MicroFake) -> claude.RunSettings:
    shape = run_command.group_defaults(MICRO)
    return claude.RunSettings(
        budget=claude.RunBudget("m", 1.0, shape.reserve_margin),
        effort=None,
        invoke=invoke,
        max_turns=shape.max_turns,
    )


def test_run_group_carries_the_history_warning_and_writes_nothing(
    review_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    review = load_review(resolve_review(review_name))
    (review.id.directory() / HISTORY_FILE).write_text("{not json", encoding="utf-8")
    assembly = AssemblyInput.load(review)
    source = assembly.source
    result = run_group(
        assembly,
        _micro_settings(MicroFake({1: []})),
        plan=_plan_for(MICRO, past_cost_usd=None),
    )
    assert isinstance(result, ShardedGroupResult)
    assert capsys.readouterr().out == ""
    assert [w["path"] for w in result.history.warnings] == [
        str(review.id.directory() / HISTORY_FILE)
    ]
    assert result.history.lines == (f"警告: {source.own.warnings[0].text()}",)
    assert result.exit_code == EXIT_OK
    assert print_group_result(result, as_json=False) == EXIT_OK
    out = capsys.readouterr().out
    assert "の指摘: 0 件" in out
    assert result.history.lines[0] in out


@pytest.mark.usefixtures("review_name")
def test_incomplete_coverage_exit_code_when_a_shard_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 一つのシャードに収まる大きさでは全滅の失敗になり、一部の失敗の分岐に届かない
    big = Path("big")
    big.mkdir()
    for name in ("a", "b"):
        (big / f"{name}.py").write_text("x = 1\n" * 3500, encoding="utf-8")
    review = create_feature_review(Path.cwd(), ["big"], name="big")
    result = run_group(
        AssemblyInput.load(review),
        _micro_settings(MicroFake({1: [], 2: None})),
        plan=_plan_for(MICRO, past_cost_usd=None),
    )
    assert result.exit_code == EXIT_INCOMPLETE_COVERAGE
    assert print_group_result(result, as_json=False) == EXIT_INCOMPLETE_COVERAGE
    assert "失敗したシャード" in capsys.readouterr().err


def test_consent_text_does_not_promise_a_ceiling(
    review_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for group in ("macro", "micro"):
        main(
            ["run", review_name, group],
            invoke=MicroFake({1: []}),
            is_terminal=lambda: True,
            read_answer=_ask(["n"], []),
        )
    err = capsys.readouterr().err
    assert "最大" not in err
    assert "1 回の目安 0.5 USD" in err
    assert "超えることがあります" in err
    assert "effort: high" in err
    assert "effort: 渡さない" in err


def test_consent_text_shows_the_resolved_effort(
    review_name: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    group = GROUP_BY_ID[MICRO]
    shape = dataclasses.replace(group.shape, effort=Effort.MEDIUM)
    monkeypatch.setitem(GROUP_BY_ID, MICRO, dataclasses.replace(group, shape=shape))
    assert "effort: medium" in _consent_err(review_name, "micro", capsys)


def test_consent_text_shows_the_mcp_line() -> None:
    plan = LaunchPlan(
        GroupBreakdown(SECURITY, 2, 0.5, has_verifier=True, past_cost_usd=None),
        can_increase=True,
        effort=None,
        expectation=EXPECTATION,
    )
    assert "MCP は使いません" in consent_text(plan)
    selected = LaunchPlan(
        plan.breakdown,
        can_increase=True,
        effort=None,
        expectation=EXPECTATION,
        mcp=McpSelection(
            (
                McpServer("mobile-sec", Path("fixture.json"), None),
                McpServer("server-sec", Path("fixture.json"), None),
            )
        ),
    )
    lines = consent_text(selected)
    assert "使う MCP: mobile-sec, server-sec" in lines
    assert "MCP は使いません" not in lines
    assert "Claude Code はこれらのサーバの道具をすべて承認なしで使います。" in lines
    assert "承認なし" not in " ".join(consent_text(plan))


def test_consent_text_links_the_input_list_before_asking_to_continue() -> None:
    plan = LaunchPlan(
        GroupBreakdown(SECURITY, 2, 0.5, has_verifier=True, past_cost_usd=None),
        can_increase=True,
        effort=None,
        expectation=EXPECTATION,
    )
    expected = (
        f"渡す情報の一覧: {terms_urls(None).security} の「レビューの入力と Claude Code」の節"
    )
    assert consent_text(plan, version_lookup=lambda: None)[-1] == expected
    # 規約の同意と同じ持ち主、リポジトリ、版の ref の下にある SECURITY.md を指す
    terms_base = terms_urls("1.2.3").terms_ja.rsplit("/", 1)[0]
    assert terms_base.endswith("/blob/v1.2.3")
    release = consent_text(plan, version_lookup=lambda: "1.2.3")[-1]
    assert (
        release
        == f"渡す情報の一覧: {terms_base}/SECURITY.md の「レビューの入力と Claude Code」の節"
    )


def _consent_err(review_name: str, group: str, capsys: pytest.CaptureFixture[str]) -> str:
    main(
        ["run", review_name, group],
        invoke=MicroFake({1: []}),
        is_terminal=lambda: True,
        read_answer=_ask(["n"], []),
    )
    return capsys.readouterr().err


@pytest.mark.usefixtures("all_principle_shapes")
def test_consent_text_breaks_the_selected_group_down_by_role(
    review_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    err = _consent_err(review_name, "micro", capsys)
    assert "この群の内訳（実装）:" in err
    assert "  発見役: 1 回 × 1 回の目安 0.5 USD = 0.5 USD" in err
    assert "検証役: 回数は見つかった指摘の数で決まり、事前には分かりません" in err
    assert "事前に分かる" not in err
    assert "検証役なし" not in err
    assert "同じレビューの群ごとの内訳" not in err
    assert "発見役の回数 × 1 回の目安の和" not in err
    assert "  方針:" not in err
    assert "  セキュリティ:" not in err
    assert (
        err.count(
            "実際の額は、検証役の回数と出力の量で変わります。この額は実額の予測ではありません。"
        )
        == 1
    )
    assert "前回の実績" not in err


def test_consent_text_shows_past_cost_once_and_avoids_cap_words_in_the_totals() -> None:
    plan = LaunchPlan(
        GroupBreakdown(MACRO, 1, 0.5, has_verifier=False, past_cost_usd=0.1234),
        can_increase=False,
        effort=None,
        expectation=EXPECTATION,
    )
    lines = consent_text(plan)
    assert "  前回の実績 0.1234 USD" in lines
    assert "  検証役なし" in lines
    for line in lines:
        if "合計" in line or "内訳" in line or "実際の額" in line:
            assert not any(word in line for word in ("上限", "目安", "以内")), line
    assert sum("前回の実績" in line for line in lines) == 1


@pytest.mark.usefixtures("real_read_answer")
def test_read_answer_returns_empty_on_eof(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert context.read_answer("続けるか（y/N） ") == ""
    assert capsys.readouterr().err == "続けるか（y/N） \n"


@pytest.mark.usefixtures("real_read_answer")
def test_eof_at_the_question_is_a_refusal(
    review_name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = MicroFake({1: []})
    declined = main(
        ["run", review_name, "micro"],
        invoke=fake,
        is_terminal=lambda: True,
        read_answer=_ask(["n"], []),
    )
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    code = main(["run", review_name, "micro"], invoke=fake, is_terminal=lambda: True)
    assert code == declined
    assert code != EXIT_OK
    assert fake.calls == []
    assert "Traceback" not in capsys.readouterr().err


def test_consent_text_for_policy_shows_diagram_and_principle_runs() -> None:
    plan = LaunchPlan(
        GroupBreakdown(
            MACRO,
            6,
            0.4,
            has_verifier=False,
            past_cost_usd=None,
            principle_limits_usd=(0.02,) * 5,
        ),
        can_increase=False,
        effort=None,
        expectation=EXPECTATION,
    )
    lines = consent_text(plan)
    expression = (
        "図の起動 1 回 × 1 回の目安 0.4 USD + 原則の起動 5 回 × 1 回の目安 0.02 USD = 0.5 USD"
    )
    assert f"  発見役: {expression}" in lines
    assert "  検証役なし" in lines


def test_consent_sum_with_a_per_call_override_covers_all_six_runs() -> None:
    breakdown = GroupBreakdown(
        MACRO,
        6,
        0.3,
        has_verifier=False,
        past_cost_usd=None,
        principle_limits_usd=(0.3,) * 5,
    )
    assert breakdown.known_usd == 1.8
    assert breakdown.calls_text() == (
        "図の起動 1 回 × 1 回の目安 0.3 USD + 原則の起動 5 回 × 1 回の目安 0.3 USD = 1.8 USD"
    )


def test_consent_expression_groups_principle_runs_by_limit() -> None:
    default = GroupBreakdown(
        MACRO,
        6,
        0.36,
        has_verifier=False,
        past_cost_usd=None,
        principle_limits_usd=(0.02,) * 4 + (0.06,),
    )
    assert default.known_usd == 0.5
    assert default.calls_text() == (
        "図の起動 1 回 × 1 回の目安 0.36 USD + 原則の起動 4 回 × 1 回の目安 0.02 USD"
        " + 原則の起動 1 回 × 1 回の目安 0.06 USD = 0.5 USD"
    )


def test_consent_expression_sums_only_the_assembled_principle_runs() -> None:
    none = GroupBreakdown(
        MACRO, 1, 0.36, has_verifier=False, past_cost_usd=None, principle_limits_usd=()
    )
    assert none.known_usd == 0.36
    assert none.calls_text() == "1 回 × 1 回の目安 0.36 USD = 0.36 USD"
    two = GroupBreakdown(
        MACRO, 3, 0.36, has_verifier=False, past_cost_usd=None, principle_limits_usd=(0.02, 0.06)
    )
    assert two.known_usd == 0.44
    assert two.calls_text() == (
        "図の起動 1 回 × 1 回の目安 0.36 USD + 原則の起動 1 回 × 1 回の目安 0.02 USD"
        " + 原則の起動 1 回 × 1 回の目安 0.06 USD = 0.44 USD"
    )


EXPECTATION = GroupExpectation(0.5, 1.0, VerifierMultiplierSource.NO_VERIFIER)
# 検証役を持つ群の見込み。倍率は既定の値から引いた形
VERIFIER_EXPECTATION = GroupExpectation(0.5, 2.5, VerifierMultiplierSource.DEFAULT)


def _expectation_for(group: GroupId) -> GroupExpectation:
    return EXPECTATION if group == MACRO else VERIFIER_EXPECTATION


_ESTIMATES_NOT_MADE = "他の群の額は見積もっていません。"


def _plan_for(group: GroupId, *, past_cost_usd: float | None) -> LaunchPlan:
    return LaunchPlan(
        GroupBreakdown(
            group,
            2,
            0.5,
            has_verifier=group != MACRO,
            past_cost_usd=past_cost_usd,
        ),
        can_increase=group != MACRO,
        effort=None,
        expectation=_expectation_for(group),
    )


@pytest.mark.parametrize("group", [MACRO, MICRO, SECURITY])
def test_consent_text_covers_only_the_selected_group(group: GroupId) -> None:
    label = GROUP_BY_ID[group].label
    lines = consent_text(_plan_for(group, past_cost_usd=0.1234))
    text = "\n".join(lines)
    assert f"この群の内訳（{label}）:" in lines
    assert "  発見役: 2 回 × 1 回の目安 0.5 USD = 1 USD" in lines
    assert ("  検証役なし" in lines) == (group == MACRO)
    assert ("  検証役: 回数は見つかった指摘の数で決まり、事前には分かりません" in lines) == (
        group != MACRO
    )
    assert "  前回の実績 0.1234 USD" in lines
    expected_line = (
        "  群の見込み: 0.5000 USD（発見役の見積もり 0.5000 USD × 検証役の倍率 1.00）"
        if group == MACRO
        else "  群の見込み: 1.2500 USD（発見役の見積もり 0.5000 USD × 検証役の倍率 2.50）"
    )
    assert expected_line in lines
    assert any(line.startswith(_ESTIMATES_NOT_MADE) for line in lines)
    assert (
        "実際の額は、検証役の回数と出力の量で変わります。この額は実額の予測ではありません。"
        in lines
    )
    assert "1 回の目安は往復の合間にしか確かめられないので、超えることがあります。" in lines
    assert "同じレビューの群ごとの内訳" not in text
    assert "発見役の回数 × 1 回の目安の和" not in text
    assert "前回の実績" not in "\n".join(consent_text(_plan_for(group, past_cost_usd=None)))


@pytest.mark.parametrize("group", ["macro", "micro", "security"])
def test_consent_text_estimate_command_is_accepted_by_the_parser(group: str) -> None:
    lines = consent_text(_plan_for(GroupId(group), past_cost_usd=None))
    notice = next(line for line in lines if line.startswith(_ESTIMATES_NOT_MADE))
    command = re.search(r"`(jigane estimate [^`]+)`", notice)
    assert command is not None
    assert "<レビュー>" in command.group(1)
    assert "<群>" in command.group(1)
    argv = command.group(1).replace("<レビュー>", "some-review").replace("<群>", group).split()
    assert argv[0] == "jigane"
    parsed = build_parser().parse_args(argv[1:])
    assert (parsed.command, parsed.review, parsed.group) == ("estimate", "some-review", group)


@pytest.mark.parametrize("group", ["macro", "micro", "security"])
def test_run_consent_shows_the_selected_group_only(
    group: str, review_name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    err = _consent_err(review_name, group, capsys)
    assert f"この群の内訳（{GROUP_BY_ID[GroupId(group)].label}）:" in err
    assert _ESTIMATES_NOT_MADE in err
    assert "同じレビューの群ごとの内訳" not in err
    assert "発見役の回数 × 1 回の目安の和" not in err


def test_launch_plan_of_a_non_policy_group_does_not_estimate_the_policy(
    review_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = load_review(resolve_review(review_name))
    assembly = AssemblyInput.load(review)
    settings = _micro_settings(MicroFake({1: []}))

    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("方針の見積もりを呼んだ")

    monkeypatch.setattr(macro_principles_run, "estimate_policy", fail)
    # 差し替えが estimator の読む名前に効くことを、方針の見積もりの呼び出しで確かめる
    with pytest.raises(AssertionError, match="方針の見積もりを呼んだ"):
        launch_plan(
            estimate_of(LaunchInput(assembly, MACRO, budget=settings.budget)),
            EXPECTATION,
            MACRO,
            settings,
        )
    for group in (MICRO, SECURITY):
        estimate = estimate_of(LaunchInput(assembly, group, budget=settings.budget))
        assert launch_plan(estimate, EXPECTATION, group, settings).group == group


def _count_calls(
    monkeypatch: pytest.MonkeyPatch, counts: dict[str, int], module: object, name: str
) -> None:
    counts[name] = 0
    original = getattr(module, name)

    def counted(*args: object, **kwargs: object) -> object:
        counts[name] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)


def test_policy_run_assembles_plan_prompt_and_principles_once_for_consent_and_run(
    review_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts: dict[str, int] = {}
    for module, name in (
        (macro, "macro_plan"),
        (macro, "build_diagram_prompt"),
        (policy_principles, "principle_prompts"),
    ):
        _count_calls(monkeypatch, counts, module, name)
    fake = MacroFake([])
    code = main(
        ["run", review_name, "macro"],
        invoke=fake,
        is_terminal=lambda: True,
        read_answer=_ask(["y"], []),
    )
    assert code == EXIT_OK
    assert fake.diagram_calls != []
    assert counts == {"macro_plan": 1, "build_diagram_prompt": 1, "principle_prompts": 1}


def test_run_sends_the_prompts_a_fresh_assembly_builds(review_name: str) -> None:
    fake = MacroFake([])
    # 同意の見積もりが先に組み立てを覚え、実行が同じものを使う
    code = main(
        ["run", review_name, "macro"],
        invoke=fake,
        is_terminal=lambda: True,
        read_answer=_ask(["y"], []),
    )
    assert code == EXIT_OK
    fresh = AssemblyInput.load(load_review(resolve_review(review_name)))
    assert [call.prompt for call in fake.diagram_calls] == [macro.macro_plan(fresh).build_prompt()]
    fresh_principles = [launch.prompt for launch in macro_principles_run.principle_launches(fresh)]
    assert sorted(call.prompt for call in fake.principle_calls) == sorted(fresh_principles)


def test_remembered_results_stay_out_of_equality_hash_and_repr(review_name: str) -> None:
    review = load_review(resolve_review(review_name))
    remembering = AssemblyInput.load(review)
    plain = AssemblyInput.from_loaded(review, remembering.source.own)
    macro.remembered_prompt(remembering)
    assert remembering == plain
    assert repr(remembering) == repr(plain)
    # compare=False の欄はハッシュからも外れる。Review が不変でなく、ハッシュ自体は元から無い
    (memo,) = [f for f in dataclasses.fields(AssemblyInput) if f.name == "_remembered"]
    assert memo.compare is False
    assert memo.repr is False
    assert memo.hash is None


@pytest.mark.parametrize("group", [MICRO, SECURITY])
def test_consent_text_shows_the_expectation_line_from_the_plan(group: GroupId) -> None:
    lines = consent_text(_plan_for(group, past_cost_usd=None))

    assert "  群の見込み: 1.2500 USD（発見役の見積もり 0.5000 USD × 検証役の倍率 2.50）" in lines
    assert any(line.startswith("  発見役:") for line in lines)
    assert not any(line.startswith("出力と推論の分を含めた見込み") for line in lines)


def test_consent_shares_group_amount_and_discloses_each_agent_destination() -> None:
    plan = _plan_for(SECURITY, past_cost_usd=None)
    claude_lines = consent_text(plan)
    codex_lines = consent_text(dataclasses.replace(plan, agent=Agent.CODEX))

    amount = "  群の見込み: 1.2500 USD（発見役の見積もり 0.5000 USD × 検証役の倍率 2.50）"
    assert amount in claude_lines
    assert amount in codex_lines
    assert any("環境の認証" in line and "Anthropic" in line for line in claude_lines)
    codex_disclosure = (
        "Codex CLI に保存された ChatGPT ログインで、OpenAI の ChatGPT（chatgpt.com）に、"
        "jigane が組み立てたコード、文書、履歴、検証資料と、"
        "許可した読み取りで取得した資料を送ります。"
    )
    assert codex_disclosure in codex_lines
    assert "Codex CLI に USD 上限を設定できません。" in codex_lines

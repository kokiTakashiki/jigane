"""既定単価と実単価による起動前検査。上流 CLI は呼ばない。"""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from fakes import RECORD, FakeInvoke

from jigane.commands import main
from jigane.commands.exit_codes import EXIT_OK, EXIT_PROCESSING_FAILURE
from jigane.groups.definitions import MACRO, MICRO, SECURITY, GroupId
from jigane.groups.policy_runs import PolicyShape
from jigane.llm_runs import claude, codex
from jigane.llm_runs.defaults import preflight_budget, resolve_run_defaults
from jigane.reviews.lifecycle import create_feature_review
from jigane.skills import input_budget
from jigane.storage.agent_selection import Agent, save_agent


@pytest.mark.parametrize(("sol_price", "limit"), [(False, 0.175), (True, 0.325)])
def test_codex_principle_keeps_the_claude_cutoff(
    monkeypatch: pytest.MonkeyPatch, limit: float, *, sol_price: bool
) -> None:
    principle = "P3"
    if sol_price:
        # P4 を起動しない場合も、Sol の単価で上限を補正する計算を検証する。
        monkeypatch.setitem(codex._PRINCIPLE_MODELS, principle, codex._SOL)
    shape = PolicyShape.DIAGRAM
    defaults = resolve_run_defaults(MACRO, shape).budget
    fake = FakeInvoke()
    native = claude.RunSettings(defaults.for_principle(principle), None, fake)
    login_budget = codex.review_budget(defaults)
    login = claude.RunSettings(login_budget, None, fake, has_spending_limit=False)
    budget = preflight_budget(login, shape=shape, principle=principle)
    assert budget.effective_limit(0, budget.launch_cost(0)) == pytest.approx(limit)
    # 75,000 字 × 3 バイト ÷ 2.25 で、Haiku の下の単価の上限 100,000 トークン。
    for prompt, stopped in (("字" * 75_000, False), ("字" * 75_000 + "a", True)):
        claude_stop = input_budget.check_input_budget(prompt, native).stop
        codex_stop = input_budget.check_input_budget(
            prompt, login, shape=shape, principle=principle
        ).stop
        assert (claude_stop is not None) == stopped
        assert codex_stop == claude_stop


@pytest.mark.parametrize(("limit", "stopped"), [(0.15, True), (0.150000001, False)])
def test_explicit_cap_compares_the_actual_price(limit: float, *, stopped: bool) -> None:
    shape = PolicyShape.DIAGRAM
    defaults = resolve_run_defaults(MACRO, shape, max_budget_usd=limit).budget
    settings = claude.RunSettings(
        codex.review_budget(defaults), None, FakeInvoke(), has_spending_limit=False
    )
    check = input_budget.check_input_budget("", settings, shape=shape, principle="P3")
    assert (check.stop is not None) == stopped
    if check.stop is not None:
        assert check.stop.estimated_usd == check.stop.limit_usd == limit


@pytest.mark.parametrize("group", [MICRO, SECURITY])
@pytest.mark.parametrize(
    ("agent", "cap", "stopped"),
    [
        (Agent.CLAUDE, "0.001", True),
        (Agent.CODEX, "0.001", True),
        (Agent.CLAUDE, "0.02", True),
        (Agent.CODEX, "0.02", False),
        (Agent.CLAUDE, "0.3", False),
        (Agent.CODEX, "0.3", False),
    ],
)
def test_normal_entries_apply_the_cap_at_the_agent_price(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    group: GroupId,
    agent: Agent,
    cap: str,
    *,
    stopped: bool,
) -> None:
    source = tmp_path / "sample.py"
    source.write_text("value = 1\n" * 50, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    review = create_feature_review(tmp_path, [source.name], name="budget")
    save_agent(agent)
    monkeypatch.setattr(codex, "platform_supported", lambda: True)
    invoke = Mock(return_value=claude.InvocationResult({"findings": []}, RECORD))
    args = [str(review.id), group.value, "--max-budget-usd-per-call", cap, "--json"]

    assert main(["estimate", *args], invoke=invoke) == EXIT_OK
    estimate = json.loads(capsys.readouterr().out)
    assert estimate["max_budget_usd_per_call"] == float(cap)
    assert ("budget_stop_warning" in estimate) == stopped
    assert main(["debug", "prompt", *args], invoke=invoke) == EXIT_OK
    prompt = json.loads(capsys.readouterr().out)["prompts"][0]["text"]
    invoke.assert_not_called()

    result = main(
        ["run", *args], invoke=invoke, is_terminal=lambda: True, read_answer=lambda _: "y"
    )
    output = json.loads(capsys.readouterr().out)
    if stopped:
        assert result == EXIT_PROCESSING_FAILURE
        assert output["error"]["kind"] == "input_budget"
        invoke.assert_not_called()
        return

    assert result == EXIT_OK
    invoke.assert_called_once()
    call = invoke.call_args.args[0]
    assert call.prompt == prompt
    assert call.budget.limit_usd == float(cap)
    model, effort = call.model, call.effort
    if agent is Agent.CODEX:
        selected = codex._invocation_model(call)
        model, effort = selected.name, selected.effort
    assert (model, effort) == (estimate["model"], estimate["effort"])


@pytest.mark.parametrize(("cap", "effective"), [(None, 0.325), (0.31, 0.31)])
def test_claude_passes_the_effective_cap_to_its_cli(
    tmp_path: Path, cap: float | None, effective: float
) -> None:
    reference = resolve_run_defaults(MACRO, PolicyShape.DIAGRAM).budget.for_principle("P3")
    defaults = resolve_run_defaults(
        MACRO, PolicyShape.DIAGRAM, max_budget_usd=cap
    ).budget.for_principle("P3")
    budget = replace(defaults, model="claude-sonnet-5-5", reference=reference)
    settings = claude.RunSettings(budget, None, FakeInvoke())
    call = settings.invocation(prompt="", json_schema={}, working_directory=tmp_path)
    assert call.budget.limit_usd == call.budget.cli_usd == effective
    argv = claude.build_command(call)
    assert argv[argv.index("--max-budget-usd") + 1] == str(effective)


def test_sol_design_budget_keeps_the_reference_stop() -> None:
    shape = PolicyShape.DESIGN
    defaults = resolve_run_defaults(MACRO, shape).budget
    native = claude.RunSettings(defaults, None, FakeInvoke())
    settings = claude.RunSettings(
        codex.review_budget(defaults), None, FakeInvoke(), has_spending_limit=False
    )
    budget = preflight_budget(settings, shape=shape)
    tokens = 87_500
    cost = budget.launch_cost(tokens)
    assert budget.model == "gpt-6.2-sol"
    assert cost.usd == 0.6375
    assert defaults.launch_cost(tokens).usd == 0.55
    assert budget.effective_limit(tokens, cost) == pytest.approx(0.6375)
    # 80,821 トークンは、以前の上限に達していた固定資料の起動前検査と同じ大きさ。
    # 「字」は 3 バイトで、概算の入力 1 トークンは 2.25 バイト。
    old_stop_prompt = "字" * 60_615 + "a"
    for run in (native, settings):
        assert input_budget.check_input_budget(old_stop_prompt, run, shape=shape).stop is None
        stopped = input_budget.check_input_budget("字" * 65_625, run, shape=shape).stop
        assert stopped is not None
        assert stopped.tokens == tokens
        assert stopped.estimated_usd == stopped.limit_usd == 0.55

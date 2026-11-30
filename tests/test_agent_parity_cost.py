"""群の見積もりと非対話実行の上限判定を、偽の起動で照合する。"""

import json
import math
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import RECORD
from pr_support import commit_all, git
from test_security import SecurityFake, write_mcp

from jigane.commands import main
from jigane.commands.exit_codes import EXIT_ESTIMATE_OVER_LIMIT, EXIT_OK
from jigane.llm_runs import codex
from jigane.llm_runs.cost import Measured, UsagePriced
from jigane.llm_runs.invocation import Invocation, InvocationResult
from jigane.reviews.lifecycle import create_feature_review, create_range_review
from jigane.storage.agent_selection import Agent, save_agent

pytestmark = pytest.mark.usefixtures("selected_agent")


@pytest.mark.parametrize("agent", list(Agent))
@pytest.mark.parametrize("remote", [True, False], ids=["remote", "local"])
def test_normal_run_stamps_the_saved_agent_and_calibrates_its_estimate(
    agent: Agent,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    remote: bool,
) -> None:
    source = tmp_path / "sample.py"
    source.write_text("value = 1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-b", "main")
    if remote:
        git(tmp_path, "remote", "add", "origin", "https://github.com/example/parity-cost.git")
    commit_all(tmp_path, "initial sample")
    source.write_text("value = 2\n", encoding="utf-8")
    commit_all(tmp_path, "change sample")
    monkeypatch.setattr(codex, "platform_supported", lambda: True)
    save_agent(agent)
    review = create_range_review(tmp_path, "HEAD~1..HEAD", name="cost")
    reader = create_range_review(tmp_path, "HEAD~1..HEAD", name="reader")
    assert review.repository_root != reader.repository_root
    args = [str(review.id), "micro", "--json"]
    assert main(["estimate", *args]) == EXIT_OK
    before = json.loads(capsys.readouterr().out)["expected"]
    assert before["verifier_multiplier"] == 2.5
    discovery = before["discovery_estimate_usd"]
    actual = 0.2
    record = replace(
        RECORD, cost=UsagePriced(actual) if agent is Agent.CODEX else Measured(actual)
    )

    def invoke(_: Invocation) -> InvocationResult:
        return InvocationResult({"findings": []}, record)

    status = main(
        ["run", *args], invoke=invoke, is_terminal=lambda: True, read_answer=lambda _: "y"
    )
    captured = capsys.readouterr()
    assert status == EXIT_OK, captured.err
    output = json.loads(captured.out)["run"]
    stored = json.loads((review.id.directory() / "runs.json").read_text("utf-8"))["micro"]
    for key, value in {
        "discovery_estimate_usd": discovery,
        "estimate_version": 2,
        "estimate_agent": agent.value,
    }.items():
        assert output[key] == stored[key] == value
    read_args = ["estimate", str(reader.id), "micro", "--json"]
    assert main(read_args) == EXIT_OK
    after = json.loads(capsys.readouterr().out)["expected"]
    assert after["verifier_multiplier_source"] == "run_records"
    assert after["verifier_multiplier"] == pytest.approx(actual / discovery)
    # 同じ回を、保存選択を変えた後の見積もりには使わない。
    save_agent(Agent.CODEX if agent is Agent.CLAUDE else Agent.CLAUDE)
    assert main(read_args) == EXIT_OK
    assert (
        json.loads(capsys.readouterr().out)["expected"]["verifier_multiplier_source"] == "default"
    )


@pytest.mark.parametrize("names", [(), ("refs",), ("refs", "baseline")])
def test_claude_mcp_group_estimate_matches_debug_run(
    names: tuple[str, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "sample.py").write_text("value = 1\n", encoding="utf-8")
    monkeypatch.chdir(root)
    review = create_feature_review(root, ["sample.py"], name="mcp-cost")
    write_mcp(("refs", "baseline", "unselected"))
    options = ["--mcps", *names] if names else []
    args = [str(review.id), "security", "--json", *options]
    fake = SecurityFake({1: []})

    assert main(["estimate", *args], invoke=fake) == EXIT_OK
    estimate = json.loads(capsys.readouterr().out)
    assert fake.calls == []
    expected = estimate["expected"]
    # Sonnet の 1 時間キャッシュ書込と出力で各 4,000 トークン、1 台につき 0.056 USD。
    assert expected["discovery_estimate_usd"] == pytest.approx(
        estimate["input_cost_usd"] + 0.056 * len(names) * len(estimate["prompt_bytes"])
    )
    amount = expected["total_usd"]
    below = math.nextafter(amount, 0.0)
    debug = ["debug", "run", *args, "--yes", "--max-usd"]

    assert main([*debug, str(below)], invoke=fake) == EXIT_ESTIMATE_OVER_LIMIT
    stopped = json.loads(capsys.readouterr().out)
    assert stopped["stopped"] == "estimate_exceeds_max_usd"
    assert stopped["estimated_usd"] == amount
    assert fake.calls == []

    assert main([*debug, str(amount)], invoke=fake) == EXIT_OK
    result = json.loads(capsys.readouterr().out)
    assert result["estimated_usd"] == result["max_usd"] == amount
    [call] = fake.calls
    assert call.mcp_server_names == names

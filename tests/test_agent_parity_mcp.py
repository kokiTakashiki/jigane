"""発見役に渡す MCP の指定と案内のパリティ。"""

import json
from pathlib import Path

import pytest
from agent_parity_fixtures import MCP_GUIDE, MCP_NAMES, AgentPlan, plans
from test_claude import fake_runner, make_invocation
from test_claude_mcp import RESULT, _call, _event, _init, _reply
from test_security import SecurityFake, s_finding, write_mcp

from jigane.commands import main
from jigane.llm_runs import claude
from jigane.reviews.lifecycle import create_feature_review
from jigane.text.prompt_labels import MCP_AVAILABLE_LABEL

__all__ = ["plans"]


@pytest.mark.parametrize(
    ("plans", "expected"),
    [("diagram", ()), ("design", ()), ("micro", ()), ("security", MCP_NAMES)],
    indirect=["plans"],
)
def test_selected_mcp(plans: tuple[AgentPlan, AgentPlan], expected: tuple[str, ...]) -> None:
    claude, codex = plans
    assert {call.mcp_server_names for call in claude.calls} == {expected}
    assert {tuple(server.name for server in call.reference_mcp) for call in codex.calls} == {
        expected
    }
    for plan in plans:
        for body in plan.bodies:
            for name, use in zip(expected, MCP_GUIDE[: len(expected)], strict=True):
                assert f"- {name}: {use}" in body


@pytest.mark.parametrize("plans", ["security"], indirect=True)
def test_security_mcp_instruction(plans: tuple[AgentPlan, AgentPlan]) -> None:
    claude, codex = (
        {line for line in plan.prompt_lines if line.startswith(MCP_AVAILABLE_LABEL.text)}
        for plan in plans
    )
    if not claude or not codex:
        pytest.fail("選んだ MCP の案内が発見役の本文にありません")
    assert claude == codex


@pytest.mark.usefixtures("selected_agent")
def test_claude_debug_registers_only_selected_mcp_for_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    source = root / "sample.py"
    source.write_text("value = 1\n" * 20, encoding="utf-8")
    review = create_feature_review(root, [source.name], name="mcp-debug")
    write_mcp((*MCP_NAMES, "unselected"))
    guide = root / "guide.toml"
    guide.write_text(
        "".join(
            f'[mcps.{name}]\nuse_for = "{use}"\n'
            for name, use in zip(MCP_NAMES, MCP_GUIDE, strict=True)
        ),
        encoding="utf-8",
    )
    args = [str(review.id), "security", "--mcps", *MCP_NAMES, "--mcp-guide", str(guide), "--json"]
    assert main(["estimate", *args]) == 0
    price = json.loads(capsys.readouterr().out)["expected"]["total_usd"]
    fake = SecurityFake({1: [s_finding(path=source.name)]})
    assert main(["debug", "run", *args, "--yes", "--max-usd", str(price)], invoke=fake) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["estimated_usd"] == price > 0
    roles = [row["role"] for row in result["run"]["invocations"]]
    assert roles == ["discovery", "rebuttal", "judge"]
    discovery, *verification = fake.calls
    assert discovery.mcp_server_names == MCP_NAMES
    assert [path.name for path in discovery.mcp_configs] == [f"{n}.json" for n in MCP_NAMES]
    assert all(use in discovery.prompt for use in MCP_GUIDE)
    for call in verification:
        assert not call.mcp_configs
        assert not call.allowed_mcp_tools
        assert not call.mcp_server_names
        assert all(use not in call.prompt for use in MCP_GUIDE)


def test_claude_mcp_records_started_servers_and_actual_reads(tmp_path: Path) -> None:
    names = ("refs", "other")
    config = tuple(tmp_path / f"{name}.json" for name in names)
    invocation = make_invocation(tmp_path, mcp_configs=config, mcp_server_names=names)
    body = {"contents": [{"uri": "fixture://document", "text": "synthetic rule"}]}
    events = (
        _init("connected", "other"),
        _call("list", "other", "ListMcpResourcesTool"),
        _reply("list", body),
        _call("read", "refs"),
        _reply("read", body),
        _event("assistant", {"type": "tool_use", "id": "lookup", "name": "mcp__other__lookup"}),
        _reply("lookup", body),
        RESULT,
    )
    stdout = "\n".join(map(json.dumps, events))
    record = claude.run(invocation, runner=fake_runner(stdout)).record
    row = record.as_row()
    assert row["mcp_started_servers"] == list(names)
    assert row["mcp_read_servers"] == ["refs"]
    restored = claude.StoredInvocationRecord.from_row(row)
    assert restored.mcp_started_servers == names
    assert restored.mcp_read_servers == ("refs",)

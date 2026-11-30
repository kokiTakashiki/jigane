import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from agent_parity_fixtures import MCP_NAMES, _create_review, _mcp_args
from fakes import MacroFake, MicroFake

from jigane.commands import main
from jigane.commands.exit_codes import EXIT_OK, EXIT_USAGE
from jigane.commands.subcommands import run as run_subcommand
from jigane.groups.definitions import PRINCIPLE_RUNS, GroupId
from jigane.groups.policy_runs import PolicyRole
from jigane.llm_runs import claude, codex
from jigane.reviews.catalog import load_review
from jigane.reviews.lifecycle import create_feature_review
from jigane.reviews.resolution import resolve_review
from jigane.skills import adversarial, policy_principles
from jigane.skills.assembly import AssemblyInput
from jigane.skills.estimator import estimate_of
from jigane.skills.launch_prompts import LaunchInput, LaunchRole
from jigane.storage.agent_selection import Agent, save_agent
from jigane.storage.store import data_home

JSON_KEYS = ["prompts", "next"]
ENTRY_KEYS = ["role", "text", "bytes"]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    for name in ("a", "b", "c"):
        (root / "src" / f"{name}.py").write_text(f"def build_{name}():\n    return 1\n", "utf-8")
    monkeypatch.chdir(root)
    create_feature_review(root, ["src"], "p")
    return root


def run_json(capsys: pytest.CaptureFixture[str], *args: str) -> dict[str, Any]:
    capsys.readouterr()
    assert main(["debug", "prompt", *args, "--json"]) == 0
    body: dict[str, Any] = json.loads(capsys.readouterr().out)
    return body


def estimate_calls(group: GroupId) -> int:
    assembly = AssemblyInput.load(load_review(resolve_review("shop:p")))
    return estimate_of(LaunchInput(assembly, group)).discovery_calls


@pytest.mark.parametrize("group", ["macro", "micro"])
@pytest.mark.usefixtures("project", "all_principle_shapes")
def test_keys_types_bytes_and_estimate_count(
    capsys: pytest.CaptureFixture[str], group: str
) -> None:
    body = run_json(capsys, "shop:p", group, "--page-size", "20")
    assert list(body) == JSON_KEYS
    assert body["next"] is None
    for entry in body["prompts"]:
        assert list(entry) == ENTRY_KEYS
        assert isinstance(entry["role"], str)
        assert entry["text"]
        assert entry["bytes"] == len(entry["text"].encode("utf-8"))
    assert len(body["prompts"]) == estimate_calls(GroupId(group))


@pytest.mark.usefixtures("project", "all_principle_shapes")
def test_macro_has_discovery_then_principles(capsys: pytest.CaptureFixture[str]) -> None:
    body = run_json(capsys, "shop:p", "macro", "--page-size", "20")
    roles = [entry["role"] for entry in body["prompts"]]
    assert roles[0] == LaunchRole.DISCOVERY.value == "discovery"
    assert set(roles[1:]) == {LaunchRole.PRINCIPLE.value}
    assert len(roles) > 1


@pytest.fixture
def value_set_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    root = tmp_path / "shop"
    src = root / "src"
    src.mkdir(parents=True)
    (src / "defs.py").write_text(
        "NAMES = ('alpha', 'beta', 'gamma')\ndef known(value):\n    return value in NAMES\n",
        encoding="utf-8",
    )
    (src / "use.py").write_text(
        "def check(mode):\n"
        "    a = mode == 'alpha'\n"
        "    b = mode in ['beta', 'gamma']\n"
        "    c = mode.startswith('alp')\n"
        "    d = mode.endswith('ma')\n"
        "    return a or b or c or d\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(root)
    create_feature_review(root, ["src"], "p")
    return "shop:p"


@pytest.fixture
def codex_macro(monkeypatch: pytest.MonkeyPatch) -> MacroFake:
    fake = MacroFake([])

    monkeypatch.setattr(codex, "run", fake)
    monkeypatch.setattr(codex, "platform_supported", lambda: True)
    assert main(["select-agent", "codex"]) == EXIT_OK
    return fake


def test_macro_p1_sends_the_value_set_definition_and_comparison_locations(
    value_set_review: str, codex_macro: MacroFake, capsys: pytest.CaptureFixture[str]
) -> None:
    prompts = run_json(capsys, value_set_review, "macro")["prompts"]
    assert (
        main(
            ["run", value_set_review, "macro"], is_terminal=lambda: True, read_answer=lambda _: "y"
        )
        == EXIT_OK
    )
    assert sorted(call.prompt for call in codex_macro.calls) == sorted(
        entry["text"] for entry in prompts
    )
    [p1] = [entry["text"] for entry in prompts if "- P1 単一の情報源" in entry["text"]]
    assert "### 値の組の表" in p1
    [row] = [line for line in p1.splitlines() if line.startswith("| src/defs.py:1 NAMES |")]
    assert "`alpha`, `beta`, `gamma`" in row
    assert "5 (src/defs.py:3 所属, src/use.py:2 等値, src/use.py:3 所属 ほか 2 件)" in row

    assert main(["select-agent", "claude"]) == EXIT_OK
    claude_prompts = run_json(capsys, value_set_review, "macro")["prompts"]
    [p4] = [entry for entry in claude_prompts if "- P4 関心の分離" in entry["text"]]
    assert [entry for entry in claude_prompts if entry != p4] == prompts


def test_codex_run_uses_the_full_p1_prompt_from_debug_prompt(
    value_set_review: str,
    codex_macro: MacroFake,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template_text = adversarial.template_text
    tail = "\n" + "通常本文の追加行\n" * 2_000 + "通常本文の末尾\n"
    monkeypatch.setattr(
        adversarial,
        "template_text",
        lambda name: template_text(name) + (tail if name == policy_principles.PROMPT else ""),
    )
    prompts = run_json(capsys, value_set_review, "macro")["prompts"]
    [p1] = [entry for entry in prompts if "- P1 単一の情報源" in entry["text"]]
    assert p1["bytes"] == len(p1["text"].encode("utf-8")) > 32_768
    assert p1["text"].endswith(tail)
    assert (
        main(
            ["run", value_set_review, "macro"], is_terminal=lambda: True, read_answer=lambda _: "y"
        )
        == EXIT_OK
    )
    assert [call.prompt for call in codex_macro.calls if call.principle == "P1"] == [p1["text"]]


def assert_launch_models(
    calls: list[claude.Invocation], estimate: dict[str, Any], agent: Agent
) -> None:
    if agent is Agent.CODEX:
        expected = {
            (launch["principle"], launch["model"], launch["effort"])
            for launch in estimate["launches"]
        }
        actual = [(call.principle, codex._invocation_model(call)) for call in calls]
        assert {(number, model.name, model.effort) for number, model in actual} == expected
    else:
        for call in calls:
            expected_model = (
                PRINCIPLE_RUNS[call.principle].model if call.principle else estimate["model"]
            )
            assert call.model == expected_model


@pytest.mark.parametrize("agent", list(Agent))
@pytest.mark.parametrize("entry", ["run", "debug run"])
@pytest.mark.parametrize("case", ["diagram", "design", "micro", "security"])
def test_preview_matches_initial_launches(
    agent: Agent,
    entry: str,
    case: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    group = GroupId.MACRO if case in {"diagram", "design"} else GroupId(case)
    root = tmp_path / "repo"
    review = _create_review(root, case, group)
    monkeypatch.chdir(root)
    save_agent(agent)
    args = [str(review.id), group.value]
    if group is GroupId.SECURITY:
        args += _mcp_args(root, data_home(), monkeypatch)

    fake = MacroFake([], output=None if group is GroupId.MACRO else {"findings": []})
    prepare = Mock(wraps=run_subcommand.prepare_run)
    login = Mock()
    monkeypatch.setattr(run_subcommand, "prepare_run", prepare)
    monkeypatch.setattr(codex, "platform_supported", lambda: True)
    monkeypatch.setattr(codex, "check_chatgpt_login", login)
    monkeypatch.setattr(codex, "run", fake)
    monkeypatch.setattr(claude, "run", fake)
    preview = run_json(capsys, *args, "--page-size", "20")
    assert preview["next"] is None
    prepare.assert_called_once()
    login.assert_not_called()
    assert fake.calls == []

    assert main(["estimate", *args, "--json"]) == EXIT_OK
    estimate = json.loads(capsys.readouterr().out)
    limit = str(estimate["expected"]["total_usd"])
    options = [] if entry == "run" else ["--yes", "--max-usd", limit]
    assert (
        main(
            [*entry.split(), *args, *options, "--json"],
            is_terminal=lambda: True,
            read_answer=lambda _: "y",
        )
        == EXIT_OK
    )
    assert prepare.call_count == 2
    assert fake.calls
    assert_launch_models(fake.calls, estimate, agent)

    selected = MCP_NAMES if group is GroupId.SECURITY else ()
    reference_mcp = selected if agent is Agent.CODEX else ()
    native_mcp = selected if agent is Agent.CLAUDE else ()
    policy_role = PolicyRole(case) if group is GroupId.MACRO else None
    discovery_group = None if group is GroupId.MACRO else group
    actual = []
    for call in fake.calls:
        assert call.mcp_server_names == native_mcp
        assert tuple(server.name for server in call.reference_mcp) == reference_mcp
        assert call.policy_role == (PolicyRole.PRINCIPLE if call.principle else policy_role)
        assert call.discovery_group == discovery_group
        role = LaunchRole.PRINCIPLE if call.principle else LaunchRole.DISCOVERY
        text = (codex.MCP_REVIEW_BOUNDARY if reference_mcp else "") + call.prompt
        actual.append((role, text, len(text.encode("utf-8"))))
    assert sorted(actual) == sorted(
        (item["role"], item["text"], item["bytes"]) for item in preview["prompts"]
    )


@pytest.mark.usefixtures("project", "all_principle_shapes")
def test_pages_walk_every_prompt_once(capsys: pytest.CaptureFixture[str]) -> None:
    whole = run_json(capsys, "shop:p", "macro", "--page-size", "20")["prompts"]
    walked: list[dict[str, Any]] = []
    after: list[str] = []
    while True:
        body = run_json(capsys, "shop:p", "macro", "--page-size", "2", *after)
        assert len(body["prompts"]) <= 2
        walked += body["prompts"]
        if body["next"] is None:
            break
        after = ["--after", body["next"]]
    assert walked == whole
    assert len(whole) > 2


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (["--page-size=0"], "--page-size"),
        (["--page-size=21"], "--page-size"),
        (["--page-size=-1"], "--page-size"),
        (["--page-size", ""], "--page-size"),
        (["--page-size", "x"], "--page-size"),
        (["--after", "x"], "--after"),
        (["--after", ""], "--after"),
        (["--after=-1"], "--after"),
        (["--page-size=+5"], "--page-size"),
        (["--page-size= 5"], "--page-size"),
        (["--page-size=5_0"], "--page-size"),
        (["--page-size=６４"], "--page-size"),
        (["--after=+5"], "--after"),
        (["--after= 5"], "--after"),
        (["--after=5_0"], "--after"),
        (["--after=６４"], "--after"),
    ],
)
@pytest.mark.usefixtures("project")
def test_bad_paging_exits_64_with_reason(
    capsys: pytest.CaptureFixture[str], extra: list[str], reason: str
) -> None:
    capsys.readouterr()
    with pytest.raises(SystemExit) as raised:
        main(["debug", "prompt", "shop:p", "micro", *extra])
    assert raised.value.code == EXIT_USAGE == 64
    assert reason in capsys.readouterr().err


@pytest.mark.usefixtures("project")
def test_bad_paging_is_refused_before_the_review_is_read(
    capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()
    with pytest.raises(SystemExit) as raised:
        main(["debug", "prompt", "shop:nothing", "micro", "--page-size=0"])
    assert raised.value.code == EXIT_USAGE


@pytest.mark.usefixtures("project")
def test_after_at_count_is_empty_page_and_beyond_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    total = len(run_json(capsys, "shop:p", "micro", "--page-size", "20")["prompts"])
    last = run_json(capsys, "shop:p", "micro", "--after", str(total))
    assert last == {"prompts": [], "next": None}
    capsys.readouterr()
    assert main(["debug", "prompt", "shop:p", "micro", "--after", str(total + 1)]) == EXIT_USAGE
    assert "--after" in capsys.readouterr().err


@pytest.mark.usefixtures("project", "all_principle_shapes")
def test_no_llm_is_launched(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[str] = []
    real_run = subprocess.run  # noqa: TID251 - 起動を数えるために包む

    def counting(args: Any, *rest: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - subprocess.run と同じ形で受ける
        if "claude" in Path(str(args[0])).name:
            launched.append(str(args[0]))
        return real_run(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "run", counting)
    for group in ("macro", "micro"):
        run_json(capsys, "shop:p", group)
    assert launched == []


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "0", "-1", "abc"])
@pytest.mark.usefixtures("project")
def test_invalid_max_budget_exits_64_without_launch(
    capsys: pytest.CaptureFixture[str], value: str
) -> None:
    fake = MicroFake({1: []})
    capsys.readouterr()
    with pytest.raises(SystemExit) as raised:
        main(
            ["debug", "prompt", "shop:p", "micro", f"--max-budget-usd-per-call={value}"],
            invoke=fake,
        )
    assert raised.value.code == EXIT_USAGE == 64
    assert "--max-budget-usd-per-call" in capsys.readouterr().err
    assert fake.calls == []

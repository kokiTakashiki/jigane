"""合成差分で両エージェントの検証資料と検証の順序を比較する。"""

import json
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fakes import (
    LOCATION,
    RECORD,
    THEMES_MARKER,
    FakeInvoke,
    d_finding,
    embedded_json,
    settings_for,
)
from pr_support import commit_all, git
from test_adversarial import make_candidate
from test_verifier_changes import synthetic_range

from jigane.commands import main
from jigane.groups.definitions import MACRO, MICRO, SECURITY, GroupId
from jigane.judgment_map.changes import CHANGES_FILE
from jigane.llm_runs import claude, codex, read_server
from jigane.reviews.lifecycle import Review
from jigane.skills import adversarial, micro, security
from jigane.skills.assembly import AssemblyInput
from jigane.skills.discovery_errors import DiscoveryError
from jigane.storage.agent_selection import Agent, save_agent

__all__ = ["synthetic_range"]


@pytest.mark.parametrize("group", [MICRO, SECURITY])
def test_diff_verification_uses_same_batches_and_materials(
    synthetic_range: Review, group: GroupId
) -> None:
    candidate = d_finding("D1" if group == MICRO else "S-CODE", "a.py")
    findings = [
        {**candidate, "claim": f"synthetic finding {i}", "references": ["synthetic reference"]}
        for i in range(11)
    ]

    def record(*, allow_tools: bool, native_tools: bool = True) -> list[str]:
        fake = FakeInvoke()

        def invoke(call: claude.Invocation) -> claude.InvocationResult:
            if call.discovery_group is not None:
                return claude.InvocationResult({"findings": findings}, RECORD)
            if THEMES_MARKER in call.prompt:
                return claude.InvocationResult({"themes": []}, RECORD)
            assert call.tools == (("Read",) if allow_tools and native_tools else ())
            assert (call.read_scope is not None) == allow_tools
            assert not call.reference_mcp
            assert not call.mcp_configs
            assert not call.allowed_mcp_tools
            return fake(call)

        run = micro.run_micro if group == MICRO else security.run_security
        settings = replace(
            settings_for(invoke),
            allow_tools=allow_tools,
            native_tools=native_tools,
            static_verification=not native_tools,
        )
        result = run(AssemblyInput.load(synthetic_range), settings)
        assert result.failed_splits == 0
        expected = ["rebuttal", "judge", "rebuttal", "judge"]
        assert [row.role for row in result.run_state.invocations or ()][: 1 + len(expected)] == [
            "discovery",
            *expected,
        ]
        return [call.prompt for call in fake.calls]

    claude_bodies = record(allow_tools=True)
    assert record(allow_tools=True, native_tools=False) == claude_bodies
    assert record(allow_tools=False) == claude_bodies
    assert [len(embedded_json(body, "候補")) for body in claude_bodies[:4]] == [10, 10, 1, 1]
    for body in claude_bodies:
        assert "+++ b/a.py" in body
        assert "- removed.py\n" in body
        assert not any(marker in body for marker in ("sample-old.pem", "fixture after rename"))


def test_static_check_keeps_other_candidates_in_the_same_batch(tmp_path: Path) -> None:
    unlisted = {**LOCATION, "path": "absent.py"}
    candidates = [
        make_candidate(claim="unconfirmed line"),
        make_candidate(claim="confirmed line"),
        make_candidate("M0", claim="alternative"),
    ]
    fake = FakeInvoke()

    def invoke(call: claude.Invocation) -> claude.InvocationResult:
        if "反証役です" in call.prompt:
            return claude.InvocationResult(
                {
                    "items": [
                        {"index": 0, "challenge": "outside evidence", "checked": [unlisted]},
                        {"index": 1, "challenge": "present evidence", "checked": [LOCATION]},
                    ]
                },
                RECORD,
            )
        return fake(call)

    result = adversarial.verify(
        candidates,
        group=MICRO,
        changes="fixture line 1\nfixture line 2",
        working_directory=tmp_path,
        settings=replace(settings_for(invoke), allow_tools=False),
        presented_lines={"a.py": {1: "fixture line 1", 2: "fixture line 2"}},
    )

    assert [row.role for row in result.invocations] == [
        "rebuttal",
        "judge",
        "alternative",
        "defense",
        "judge",
    ]
    assert [finding.candidate for finding in result.findings] == candidates[1:]
    [unverified] = result.unverified
    assert unverified.candidate == candidates[0]
    assert unverified.reason is adversarial.UnverifiedReason.MATERIALS_MISSING
    assert "absent.py" not in fake.calls[0].prompt


def test_invalid_stored_diff_stops_before_static_discovery(synthetic_range: Review) -> None:
    saved = synthetic_range.id.directory() / CHANGES_FILE
    saved.write_text("synthetic invalid diff\n", encoding="utf-8")

    def unexpected_launch(_call: claude.Invocation) -> claude.InvocationResult:
        pytest.fail("差分を照合できない場合は起動しない")

    settings = replace(settings_for(unexpected_launch), allow_tools=False)
    with pytest.raises(DiscoveryError, match="ファイルの見出しが見つからない"):
        micro.run_micro(AssemblyInput.load(synthetic_range), settings)


def _check_mcp_files(server: dict[str, Any], cwd: Path) -> None:
    assert server["required"] is True
    assert server["enabled_tools"] == []
    assert server["command"] == sys.executable
    assert server["args"][:4] == ["-I", "-B", "-m", "jigane.llm_runs.read_server"]
    assert Path(server["args"][-1]).parent == cwd
    requests = [
        ("initialize", {"protocolVersion": "2025-06-18"}),
        ("tools/list", {}),
        ("resources/templates/list", {}),
        ("resources/read", {"uri": read_server.URI_PREFIX + "reference%20%E6%A0%B9%E6%8B%A0.py"}),
        *[
            ("resources/read", {"uri": read_server.URI_PREFIX + path})
            for path in (
                "renamed.txt",
                ".ENV.fixture",
                ".git/config",
                "%2e%2e/outside.txt",
                "%2Foutside.txt",
                "external.txt",
                "missing.py",
            )
        ],
        ("tools/call", {"name": "write"}),
    ]
    messages = "".join(
        json.dumps({"jsonrpc": "2.0", "id": index, "method": method, "params": params}) + "\n"
        for index, (method, params) in enumerate(requests)
    )
    result = subprocess.run(  # noqa: TID251, S603 テスト用の内部 Python サーバーを起動する
        [server["command"], *server["args"]],
        cwd=cwd,
        input=messages,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=True,
    )
    initialized, listed, templates, allowed, *denied, write = map(
        json.loads, result.stdout.splitlines()
    )
    assert initialized["result"]["capabilities"] == {"resources": {}}
    assert listed["result"] == {"tools": []}
    assert templates["result"]["resourceTemplates"][0]["uriTemplate"].startswith(
        read_server.URI_PREFIX
    )
    assert allowed["result"]["contents"][0]["text"] == "support = 3\n"
    assert [item["error"]["code"] for item in denied] == [-32002] * 7
    assert write["error"]["code"] == -32601


@pytest.fixture
def boundary_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "remote", "add", "origin", "https://github.com/octo/synthetic.git")
    source = repo / "a.py"
    source.write_text("# fixture\nx = 1\n", encoding="utf-8")
    (repo / "reference 根拠.py").write_bytes(b"support = 3\n")
    (repo / "original.pem").write_text("synthetic withheld content\n", encoding="utf-8")
    (repo / "design.md").write_text("# 設計\n\n`a.py` の処理を確かめる。\n", encoding="utf-8")
    commit_all(repo, "base")
    git(repo, "mv", "original.pem", "renamed.txt")
    source.write_text("# fixture\nx = 2\n", encoding="utf-8")
    commit_all(repo, "change")
    (repo / ".ENV.fixture").write_text("synthetic secret\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("synthetic outside\n", encoding="utf-8")
    (repo / "external.txt").symlink_to(outside)
    monkeypatch.chdir(repo)
    return repo


@pytest.mark.parametrize("group", [MICRO, SECURITY, MACRO])
def test_cli_codex_read_boundary(
    group: GroupId,
    boundary_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    save_agent(Agent.CODEX)
    monkeypatch.setenv("CODEX_HOME", str(boundary_repo.parent / "codex-login"))
    monkeypatch.setattr(codex, "platform_supported", lambda: True)
    create = ["design-doc", "design.md"] if group == MACRO else ["range", "HEAD~1..HEAD"]
    assert main(["new", *create, "--name", "boundary"]) == 0
    capsys.readouterr()

    launches: list[Path] = []
    fake = FakeInvoke()

    def launch(
        args: list[str], *, cwd: Path, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if args[1] == "login":
            return subprocess.CompletedProcess(args, 0, "Logged in using ChatGPT", "")
        assert "mcp_servers={}" in args
        read_configs = [arg for arg in args if arg.startswith("mcp_servers.")]
        prompt = kwargs["input"]
        assert isinstance(prompt, str)
        schema = json.loads(
            Path(args[args.index("--output-schema") + 1]).read_text(encoding="utf-8")
        )
        output: dict[str, Any] | None
        if group == MACRO:
            assert not read_configs
            output = {"findings": [], "merged": [], "discarded": []}
        else:
            [read_config] = read_configs
            servers = tomllib.loads(read_config)["mcp_servers"]
            assert list(servers) == ["jigane_read"]
            assert args[args.index("--sandbox") + 1] == "read-only"
            assert "shell_tool" in args
            if "findings" in schema["properties"]:
                _check_mcp_files(servers["jigane_read"], cwd)
                finding = d_finding("D1" if group == MICRO else "S-CODE", "a.py")
                output = {"findings": [{**finding, "references": ["synthetic reference"]}]}
            elif "反証役です" in prompt:
                output = {"items": [{"index": 0, "checked": [LOCATION], "challenge": "fixture"}]}
            elif THEMES_MARKER in prompt:
                output = {"themes": []}
            else:
                if "反証を受けて判定" in prompt:
                    assert "2: x = 2" in prompt
                output = fake(
                    settings_for(fake).invocation(
                        prompt=prompt, json_schema=schema, working_directory=boundary_repo
                    )
                ).structured_output
        launches.append(cwd)
        Path(args[args.index("--output-last-message") + 1]).write_text(
            json.dumps(output), encoding="utf-8"
        )
        event = {"type": "turn.completed", "usage": {"input_tokens": 2, "output_tokens": 300}}
        return subprocess.CompletedProcess(args, 0, json.dumps(event), "")

    monkeypatch.setattr(codex, "run_codex_resolved", launch)
    status = main(["run", "boundary", group, "--json"])
    result = capsys.readouterr()
    assert status == 0, result.err
    rows = json.loads(result.out)["run"]["invocations"]
    assert rows
    assert all("mcp_read_servers" not in row for row in rows)
    assert len(launches) == len(set(launches))
    assert not any(path.exists() for path in launches)

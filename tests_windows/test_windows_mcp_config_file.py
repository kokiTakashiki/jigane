"""Windows の登録済み Claude Code MCP のパスと ACL を確かめる。"""

import _winapi
import os
import subprocess
from pathlib import Path

import pytest

from jigane.commands import main
from jigane.commands.exit_codes import EXIT_PROCESSING_FAILURE
from jigane.llm_runs import claude, windows_mcp_acl
from jigane.reviews.lifecycle import create_feature_review
from jigane.skills.mcp import MCP_CONFIG_DIRECTORY, McpSelection, SecurityConfigError
from jigane.storage.agent_selection import Agent, save_agent


@pytest.fixture
def registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "data with spaces"
    monkeypatch.setenv("JIGANE_HOME", str(home))
    monkeypatch.delenv("JIGANE_MCP_HOME", raising=False)
    path = home / MCP_CONFIG_DIRECTORY / "refs.json"
    path.parent.mkdir(mode=0o700, parents=True)
    path.write_text('{"mcpServers": {"refs": {"command": "fixture"}}}', encoding="utf-8")
    return path


def _change_acl(path: Path, operation: str, access: str) -> None:
    executable = Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe"
    # 下の試験が一時ディレクトリに作る登録だけを変更する。出力は判定に使わない。
    subprocess.run([str(executable), str(path), operation, access], check=True)  # noqa: S603, TID251 試験用 ACL の作成に限る


def test_native_mcp_path_is_passed_as_one_argument(tmp_path: Path, registration: Path) -> None:
    selection = McpSelection.load(("refs",))
    invocation = claude.Invocation(
        "prompt",
        {},
        tmp_path,
        claude.LaunchBudget(0.1, 0.09),
        "test",
        mcp_configs=selection.config_paths,
        mcp_server_names=selection.names,
    )
    argv = claude.build_command(invocation)
    assert argv[argv.index("--mcp-config") + 1] == str(registration.resolve())


@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_native_mcp_stops_before_launch_when_others_can_write(
    registration: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], *, directory: bool
) -> None:
    save_agent(Agent.CLAUDE)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "example.py").write_text("value = 1\n", encoding="utf-8")
    review = create_feature_review(workspace, ["example.py"], name="mcp-acl")

    target = registration.parent if directory else registration
    # FILE_WRITE_DATA（ディレクトリでは FILE_ADD_FILE）だけで止まる。
    _change_acl(target, "/grant", "*S-1-1-0:(WD)")

    def unexpected_consent(_prompt: str) -> str:
        pytest.fail("ACL の検査が起動準備を止めませんでした")

    assert (
        main(
            ["run", str(review.id), "security", "--mcps", "refs"],
            is_terminal=lambda: True,
            read_answer=unexpected_consent,
        )
        == EXIT_PROCESSING_FAILURE
    )
    assert (
        f"{target.resolve()} は他の利用者が書き込める可能性があります" in capsys.readouterr().err
    )


@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_native_mcp_warns_when_others_can_only_read(
    registration: Path, caplog: pytest.LogCaptureFixture, *, directory: bool
) -> None:
    target = registration.parent if directory else registration
    _change_acl(target, "/grant", "*S-1-1-0:(RD)")
    assert McpSelection.load(("refs",)).config_paths == (registration.resolve(),)
    assert any(
        f"{target.resolve()} は他の利用者が読み取れる可能性があります" in message
        for message in caplog.messages
    )


def test_native_mcp_respects_deny_before_group_allow(
    registration: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _change_acl(registration, "/grant", "*S-1-5-11:(RD,WD)")  # Authenticated Users
    _change_acl(registration, "/deny", "*S-1-1-0:(WD)")  # Everyone
    assert McpSelection.load(("refs",)).config_paths == (registration.resolve(),)
    assert any("読み取れる可能性" in message for message in caplog.messages)


def test_native_mcp_stops_when_acl_cannot_be_read(
    registration: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(path: Path, *, directory: bool) -> windows_mcp_acl.Access:
        if directory:
            return windows_mcp_acl.Access(0)
        assert path == registration.resolve()
        raise OSError("fixture")

    monkeypatch.setattr(windows_mcp_acl, "other_access", unavailable)
    with pytest.raises(SecurityConfigError, match="Windows ACL を確認できません"):
        McpSelection.load(("refs",))


def test_native_mcp_refuses_junction_for_registration_directory(registration: Path) -> None:
    directory = registration.parent
    real = directory.with_name("real")
    directory.rename(real)
    create_junction = vars(_winapi)["CreateJunction"]
    create_junction(str(real), str(directory))
    with pytest.raises(SecurityConfigError, match="通常のディレクトリ"):
        McpSelection.load(("refs",))


def test_native_mcp_refuses_directory_for_registration_file(registration: Path) -> None:
    registration.unlink()
    registration.mkdir()
    with pytest.raises(SecurityConfigError, match="通常のファイル"):
        McpSelection.load(("refs",))

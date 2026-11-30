"""汎用のプロセス起動とレビューエージェントの起動を分ける回帰。"""

from collections.abc import Callable

import pytest

from jigane.git import process
from jigane.llm_runs import claude


@pytest.mark.parametrize(
    "launch", [process.run_command, process.run_command_bytes, process.run_resolved]
)
@pytest.mark.parametrize(
    "executable", ["codex", "Codex.EXE", "/opt/bin/codex", "env", "sh", "git.cmd"]
)
def test_generic_launch_refuses_external_tools(
    launch: Callable[..., object], executable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("拒むべき実行ファイルが起動処理に到達した")

    monkeypatch.setattr(process, "_run_resolved", unexpected)
    with pytest.raises(process.CommandError, match="一覧"):
        launch([executable, "--version"])


def test_generic_launch_refuses_a_reviewer_binary_named_like_an_allowed_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(claude.CLAUDE_BINARY_ENVIRONMENT, "/opt/reviewer/git.exe")
    with pytest.raises(process.CommandError, match=r"jigane\.llm_runs"):
        process.run_resolved(["git", "--version"])

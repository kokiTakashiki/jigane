"""外部コマンドの起動の窓口。"""

import errno
import ntpath
import os
import shutil
import subprocess
import sys
from pathlib import Path, PureWindowsPath
from typing import Any

from jigane.git.environment import GIT_LOCATION_VARIABLES


class CommandError(Exception):
    def __init__(
        self,
        args_run: list[str],
        stderr: str,
        *,
        stdout: str = "",
        returncode: int | None = None,
        missing_executable: bool = False,
        cwd: Path | None = None,
    ) -> None:
        where = f" (作業ディレクトリ: {cwd})" if cwd is not None else ""
        super().__init__(f"コマンドが失敗しました: {' '.join(args_run)}{where}\n{stderr}")
        self.command = args_run
        self.cwd = cwd
        self.stderr = stderr
        # 子の標準出力と終了コード。終了コード 1 と 3 は結果なので、呼ぶ側が標準出力を読む
        self.stdout = stdout
        self.returncode = returncode
        # 実行ファイルが PATH に無く、起動できなかった失敗
        self.missing_executable = missing_executable


def _launch_name(command: str) -> str:
    """一覧と突き合わせる名前。小文字にし、拡張子は ".exe" だけを落とす。

    git.sh や git.cmd は別の実体なので、拡張子ごと残して一覧の外にする。
    """
    name = PureWindowsPath(command).name.lower()
    return name.removesuffix(".exe")


# sh や env などの中継も含め、この一覧の外は汎用の入口から起動しない。
LAUNCHABLE_EXECUTABLES = frozenset({"git", "gh"})
# 別の起動口の差し替え先と名前が重なっても、その実体は汎用の入口から起動しない。
REVIEW_EXECUTABLE_ENVIRONMENT = "JIGANE_CLAUDE_BINARY"


def _refuse_unlisted(args: list[str]) -> None:
    if not args:
        # 空の argv は subprocess が起動の失敗として扱う。名前が無いので一覧に当てられない
        return
    name = _launch_name(args[0])
    replacement = os.environ.get(REVIEW_EXECUTABLE_ENVIRONMENT)
    if (
        replacement
        and PureWindowsPath(args[0]).stem.lower() == PureWindowsPath(replacement).stem.lower()
    ):
        raise CommandError(args, "レビューエージェントの差し替え先は jigane.llm_runs から起動する")
    if name not in LAUNCHABLE_EXECUTABLES:
        allowed = "、".join(sorted(LAUNCHABLE_EXECUTABLES))
        raise CommandError(
            args,
            f"{name} は起動してよい実行ファイルの一覧（{allowed}）に無い。"
            "sh、env、cmd などの中継で別の実行ファイルを起動することも認めない",
        )


def child_environment(args: list[str], env: dict[str, str] | None) -> dict[str, str] | None:
    """git の場所の変数を除いた環境を返す。何も起動しない。"""
    # git 以外には手を付けない。他のコマンドが孫として起こす git へ変数を渡す意図まで消さないため
    if not args or _launch_name(args[0]) != "git":
        return env
    base = os.environ if env is None else env
    cleaned = {k: v for k, v in base.items() if k not in GIT_LOCATION_VARIABLES}
    # 資格情報の問いで止まらず、ext:: など外のコマンドを使う転送を許さない
    cleaned["GIT_TERMINAL_PROMPT"] = "0"
    cleaned["GIT_ALLOW_PROTOCOL"] = "file:https:ssh"
    return cleaned


# cmd.exe が構文として読む文字。.cmd と .bat は cmd.exe を通って起動され、引数の引用符の
# 扱いが Python の組み立てと食い違うため、これらを含む引数は安全に渡せない（BatBadBut）
CMD_SPECIAL_CHARACTERS = frozenset('&|<>^%!"\r\n')
CMD_SCRIPT_SUFFIXES = (".cmd", ".bat")


def launch_failure(
    args: list[str], cwd: Path | None, error: FileNotFoundError
) -> CommandError | None:
    """起動時の FileNotFoundError を、コマンドの名前を挙げた CommandError に変える。

    None は変換しないという意味で、呼び出し側が元の例外を投げ直す。
    """
    if not args:
        return None
    if error.filename == args[0]:
        return CommandError(
            args,
            f"実行ファイルが見つかりません: {args[0]}",
            missing_executable=True,
            cwd=cwd,
        )
    if error.filename is None and (cwd is None or cwd.is_dir()):
        # Windows の CreateProcess の WinError 2 は filename を持たない。作業ディレクトリが
        # 在るのに起動できないのは、コマンド側（.cmd の先の実行ファイルなど）の失敗
        return CommandError(args, f"コマンドを起動できませんでした: {args[0]} ({error})", cwd=cwd)
    # 作業ディレクトリが無い場合も FileNotFoundError になるので、実行ファイルでなければ変換しない
    return None


def find_executable(name: str, path: str) -> str | None:
    """path の絶対パスの項目だけを順に引く。

    POSIX でも PATH の空の項目や相対の項目（direnv の .envrc が足すものなど）は現在の
    作業ディレクトリを指し、Windows の which は path の前に作業ディレクトリを足す。
    jigane はレビュー対象の木の中で走りうるので、どちらも項目ごとに自分で引いて避ける。
    """
    if "\\" in name or "/" in name:
        # 利用者がディレクトリを書いた名前は、その場所だけを which に探させる
        return shutil.which(name)
    windows = is_windows()
    for directory in path.split(";" if windows else os.pathsep):
        if not (ntpath.isabs(directory) if windows else Path(directory).is_absolute()):
            continue
        candidate = ntpath.join(directory, name) if windows else str(Path(directory) / name)
        found = shutil.which(candidate)
        if found is not None:
            return found
    return None


def resolve_command(
    args: list[str],
    env: dict[str, str] | None,
    *,
    unsafe_script_remedy: str = ".exe の実行ファイルを PATH の先に置いてください",
) -> list[str]:
    """先頭を、PATH の絶対パスの項目から引いた実行ファイルのパスに解く。

    先頭がスラッシュかバックスラッシュを含む名前のときは PATH を見ず、書かれた場所だけを引く。
    相対パスで書かれていれば、解いた結果も相対パスのままになりうる。

    CreateProcess が拡張子の無い名前に補うのは .exe だけなので、npm が置く claude.cmd などは
    PATHEXT を見る which で解かないと起動できない。POSIX でも、PATH の相対の項目にある
    実体を選ばないよう、起動の前に自分で解く。
    """
    if not args:
        return args
    path = (os.environ if env is None else env).get("PATH")
    if path is None:
        path = os.environ.get("PATH", "")
    found = find_executable(args[0], path)
    if found is None:
        raise CommandError(
            args,
            f"実行ファイルが見つかりません: {args[0]}",
            missing_executable=True,
        )
    if found.lower().endswith(CMD_SCRIPT_SUFFIXES):
        unsafe = [a for a in [found, *args[1:]] if CMD_SPECIAL_CHARACTERS & set(a)]
        if unsafe:
            raise CommandError(
                args,
                f"{found} は cmd.exe を通って起動されるため、cmd.exe の特別な文字"
                '（& | < > ^ % ! " と改行）を含む JSON などの引数を安全に渡せません。'
                f"{unsafe_script_remedy}",
            )
    return [found, *args[1:]]


def run_resolved(
    args: list[str],
    **kwargs: Any,  # noqa: ANN401 subprocess.run の引数を、呼び出し側が選んだまま渡す
) -> subprocess.CompletedProcess[str]:
    """subprocess.run に、resolve_command と launch_failure の変換を足したもの。

    LAUNCHABLE_EXECUTABLES に無い名前は断る。
    """
    _refuse_unlisted(args)
    return _run_resolved(args, **kwargs)


def _run_resolved(
    args: list[str],
    **kwargs: Any,  # noqa: ANN401 subprocess.run の引数を、呼び出し側が選んだまま渡す
) -> subprocess.CompletedProcess[str]:
    """起動と OS エラーの変換。呼び出しは git と各アダプターの検査済みの口に限る。"""
    launched = resolve_command(args, kwargs.get("env"))
    try:
        return subprocess.run(launched, **kwargs)  # noqa: PLW1510 check は呼び出し側が渡す
    except FileNotFoundError as error:
        failure = launch_failure(args, kwargs.get("cwd"), error)
        if failure is None:
            raise
        raise failure from error
    except NotADirectoryError as error:
        # Windows の CreateProcess は、作業ディレクトリが無いと WinError 267 の
        # NotADirectoryError を出す。POSIX の FileNotFoundError と同じ失敗として揃える
        cwd = kwargs.get("cwd")
        if cwd is None or Path(cwd).is_dir():
            raise
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(cwd)) from error


def _command_error(
    args: list[str], error: subprocess.CalledProcessError, cwd: Path | None
) -> CommandError:
    """CalledProcessError を CommandError にする。バイト列の出力は置換で復号する。"""

    def text(output: str | bytes | None) -> str:
        if isinstance(output, bytes):
            return output.decode("utf-8", errors="replace")
        return output or ""

    return CommandError(
        args,
        text(error.stderr),
        stdout=text(error.stdout),
        returncode=error.returncode,
        cwd=cwd,
    )


def run_command(
    args: list[str],
    cwd: Path | None = None,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    # 検査で差し替える入口（文字列で受ける側）。外部コマンドはここか run_command_bytes を通す
    try:
        completed = run_resolved(
            args,
            cwd=cwd,
            input=stdin,
            env=child_environment(args, env),
            check=True,
            text=True,
            encoding="utf-8",
            capture_output=True,
        )
    except subprocess.CalledProcessError as error:
        raise _command_error(args, error, cwd) from error
    return completed.stdout


def run_command_bytes(
    args: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin: bytes | None = None,
) -> bytes:
    """run_command のバイト列版。標準出力を復号せずに返す。

    git show の本文のように、UTF-8 でない中身や NUL を含む中身を、呼ぶ側が検査するために使う。
    外部コマンドは run_command と同じく、この二つの入口だけが起動する。
    """
    try:
        completed = run_resolved(
            args,
            cwd=cwd,
            input=stdin,
            env=child_environment(args, env),
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as error:
        raise _command_error(args, error, cwd) from error
    # run_resolved の注釈は文字列版だが、text を渡さなければ中身はバイト列
    output: bytes = completed.stdout  # type: ignore[assignment]
    return output


def is_windows() -> bool:
    return sys.platform == "win32"


# 確認の文の終わり。jigane/commands/context.py の read_answer が標準エラーへ出す問いの末尾と揃える
CONSENT_PROMPT_END = "（y/N） "

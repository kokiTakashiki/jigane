"""SECURITY.md の「レビューの入力と Claude Code」に、Claude Code へ渡す情報の表を作る。

    uv run --locked python scripts/generate_claude_inputs_table.py [--check]

表は jigane.llm_runs.claude_inputs の ClaudeInput の項目から作り、SECURITY.md の開始と終了の
印の間に書く。印の外は一文字も変えない。--check は書かずに、印の間が最新かだけを見る。
"""

import argparse
import sys
from pathlib import Path

from generated_regions import check_or_write, fail, read_exact, replace_region

from jigane.groups.definitions import GroupId
from jigane.llm_runs.claude_inputs import Channel, ClaudeInput, GroupRole

ROOT = Path(__file__).resolve().parent.parent

SCRIPT = "scripts/generate_claude_inputs_table.py"
BEGIN = f"<!-- BEGIN GENERATED: claude-inputs-table ({SCRIPT}) -->"
END = "<!-- END GENERATED: claude-inputs-table -->"

CHANNEL_NAMES: dict[Channel, str] = {
    Channel.PROMPT: "標準入力",
    Channel.ARGV: "コマンドの引数",
    Channel.ENVIRONMENT: "環境変数",
    Channel.CWD: "作業ディレクトリ",
}

# 渡さないものの項目。これだけを表 2 へ回し、表 1 からは除く
NOT_PASSED = ClaudeInput.REMOVED_ENVIRONMENT

OUTSIDE_SENTENCE = (
    "Claude Code が自分で足してモデルへ送る情報（Claude Code の版や設定による）は、"
    "この表の外です。環境の節（作業ディレクトリのパス、OS）とログイン中のアカウントの"
    "メールアドレスは、claude 2.1.308 で、jigane の指定でも API キーでの認証でも"
    "入ることを確かめました。切る手段は確かめた範囲で見つかっていません。"
    "リポジトリの状態の節は、`--settings` の `includeGitInstructions: false` で切っていて、"
    "claude 2.1.308 で消えることを確かめました。"
)
GROUPS_SENTENCE = "「渡る群」の macro は方針、micro は実装、security はセキュリティの群です。"
# 道具の名前は claude.py の build_command と security.py の DISCOVERY_TOOLS が渡すもの
ENVIRONMENT_SENTENCE = (
    "上の表の条件に従って、環境変数が Claude Code の子プロセスに引き継がれます。"
    "jigane が渡す組み込みの道具は、役に応じて `Read`、`Grep`、`Glob` に限ります。"
    "`--restricted` と `blockReadsOutsideWorkingDirectories` でこれらの道具による読み取りを"
    "作業ディレクトリ内に限り、既知の秘密のファイル名などの読み取りも拒みます。"
    "セキュリティの群で `--mcps` を指定した場合は、発見役に限って選んだ参照 MCP サーバを渡し、"
    "資源の一覧・本文取得の道具 `ListMcpResourcesTool`、`ReadMcpResourceTool` と、"
    "選んだサーバ固有の道具も許可します。"
    "Claude Code が起動する MCP サーバのプロセスは、"
    "環境変数を受け継ぐことがあります。"
    "その道具が何を読んでモデルへ返すかは、サーバによります。"
)


def cell(text: str) -> str:
    """表のセルに入れる文。縦線は escape し、改行は空白にする。"""
    return text.replace("|", "\\|").replace("\n", " ")


def roles_text(roles: tuple[GroupRole, ...]) -> str:
    """渡る群の名前を GroupId の順に並べる。役の名前は利用者に意味が無いので載せない。"""
    present = {group_role.group for group_role in roles}
    return "、".join(group.value for group in GroupId if group in present)


def render_table() -> str:
    """印を含む表の全文を返す。"""
    lines = [
        BEGIN,
        "",
        OUTSIDE_SENTENCE,
        "",
        GROUPS_SENTENCE,
        "",
        "#### 渡すもの",
        "",
        "| 経路 | 中身 | 渡る群 | 利用者も手で渡せるか |",
        "| --- | --- | --- | --- |",
    ]
    for item in ClaudeInput:
        if item is NOT_PASSED:
            continue
        spec = item.value
        can_provide = "はい" if spec.user_can_provide else "いいえ"
        lines.append(
            f"| {CHANNEL_NAMES[spec.channel]} | {cell(spec.content)} "
            f"| {cell(roles_text(spec.roles))} "
            f"| {can_provide}（{cell(spec.user_can_provide_reason)}） |"
        )
    removed = NOT_PASSED.value
    lines += [
        "",
        ENVIRONMENT_SENTENCE,
        "",
        "#### 渡さないもの",
        "",
        "| 経路 | 中身 | 理由 |",
        "| --- | --- | --- |",
        (
            f"| {CHANNEL_NAMES[removed.channel]} | {cell(removed.content)} "
            f"| {cell(removed.user_can_provide_reason)} |"
        ),
        "",
        END,
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SECURITY.md の Claude Code への入力の表を作る")
    parser.add_argument("--root", type=Path, default=ROOT, help="SECURITY.md の置き場")
    parser.add_argument("--check", action="store_true", help="書かずに、最新かだけを見る")
    arguments = parser.parse_args(argv)
    path = arguments.root / "SECURITY.md"
    try:
        expected = replace_region(read_exact(path), BEGIN, END, render_table(), "SECURITY.md")
    except ValueError as error:
        return fail(error)
    return check_or_write(
        path,
        expected,
        check=arguments.check,
        guidance="`make generate`（Windows は `just generate`）で作り直す",
    )


if __name__ == "__main__":
    sys.exit(main())

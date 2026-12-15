"""Claude Code CLI の起動層。"""

import json
import os
import re
import subprocess
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

from jigane.git import process, protected_paths
from jigane.git.process import CommandError, is_windows, launch_failure
from jigane.groups.definitions import Effort
from jigane.llm_runs import claude_mcp
from jigane.llm_runs import invocation as invocation_types
from jigane.llm_runs.codex_mcp import StdioServer
from jigane.llm_runs.cost import (
    BudgetOutcome,
    Cost,
    Measured,
    NotCharged,
    Unreported,
    cost_as_record,
    cost_from_record,
    total_by_source,
    with_limit,
)
from jigane.llm_runs.pricing import (
    InputCost,
    billed_input_tokens,
    billed_launch_cost,
    estimate_input_tokens,
    input_cost_usd,
    tier_prices,
)
from jigane.text.json_input import JsonTooDeepError, loads_bounded

# 呼び出し元と試験の import を共通型に移し終えるまで、claude からも同じ型を公開する。
FailureKind = invocation_types.FailureKind
Invocation = invocation_types.Invocation
ClaudeInvocationError = invocation_types.InvocationError
InvocationResult = invocation_types.InvocationResult
Invoke = invocation_types.Invoke
LaunchBudget = invocation_types.LaunchBudget
SECRET_FILE_PATTERNS = protected_paths.SECRET_FILE_PATTERNS
is_secret_file = protected_paths.is_secret_file
protected_read_path = protected_paths.protected_read_path


@dataclass(frozen=True)
class StoredInvocationRecord:
    """runs.json に保存される起動の記録。書く側（InvocationRecord）もこの型の系統で上限を持つ。"""

    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    # 使った額とその出所。payload から作るのは parse_record の一か所
    cost: Cost
    duration_ms: int
    num_turns: int
    is_error: bool
    terminal_reason: str | None
    permission_denials: int
    # 起動した時刻（UTC、秒までの ISO 8601）。起動の直前に取る
    started_at: str
    # この起動が持っていた上限。上限の欄が無い古い記録は None
    max_budget_usd: float | None
    # この起動のモデル。実行の中で起動ごとにモデルが違う形があるので起動で残す。古い記録は None
    model: str | None = None
    usage_incomplete: bool = False
    response_model: str | None = None
    mcp_read_servers: tuple[str, ...] | None = None
    mcp_started_servers: tuple[str, ...] | None = None

    def usage_fields(self) -> dict[str, Any]:
        """額を除く欄。額と出所は cost_as_record が書く。"""
        usage = {
            item.name: getattr(self, item.name)
            for item in fields(StoredInvocationRecord)
            if item.name != "cost"
        }
        if usage["max_budget_usd"] is None:
            del usage["max_budget_usd"]
        if usage["model"] is None:
            del usage["model"]
        if self.response_model is None:
            del usage["response_model"]
        if not self.usage_incomplete:
            del usage["usage_incomplete"]
        for key in ("mcp_read_servers", "mcp_started_servers"):
            if usage[key] is None:
                del usage[key]
            else:
                usage[key] = list(usage[key])
        return usage

    def as_row(self) -> dict[str, Any]:
        """runs.json の invocations の行の、起動の記録の部分。"""
        return {**self.usage_fields(), **cost_as_record(self.cost)}

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "StoredInvocationRecord":
        """行から起動の記録の欄だけを読む。上限の欄の無い古い行は None。started_at は必須。

        names に無い鍵（過去に書いた session_id など）は読まずに捨てる。
        """
        names = {item.name for item in fields(cls)} - {"cost"}
        # 欠けた行は KeyError、読めない時刻は ValueError（文字列でなければ TypeError）で止まる
        datetime.fromisoformat(row["started_at"])
        return cls(
            **{
                "max_budget_usd": None,
                "model": None,
                **{key: row[key] for key in names if key in row},
                **{
                    key: tuple(values) if isinstance(values := row.get(key), list) else None
                    for key in ("mcp_read_servers", "mcp_started_servers")
                },
            },
            cost=cost_from_record(dict(row)),
        )

    def budget_outcome(self, failure_kind: "FailureKind | None") -> BudgetOutcome | None:
        """上限について言える結果の唯一の出所。保存する値も、読み直した値もここから導く。

        failure_kind は失敗した起動の種類で、成功した起動は None。失敗した起動は、種類だけが
        上限で止まったかを言う。失敗に超過の判定は当てない（部分の費用は上限を超えうるため）。
        """
        if failure_kind is not None:
            return (
                BudgetOutcome.STOPPED_AT_LIMIT
                if failure_kind is FailureKind.BUDGET_EXCEEDED
                else None
            )
        return BudgetOutcome.EXCEEDED_AFTER_SUCCESS if self.exceeded_after_success() else None

    def exceeded_after_success(self) -> bool:
        """成功した起動の費用が、この記録の持つ上限を超えたか。上限の無い記録は超えたと言えない。"""
        if self.max_budget_usd is None:
            return False
        return total_by_source([self.cost]).usd > self.max_budget_usd


@dataclass(frozen=True)
class InvocationRecord(StoredInvocationRecord):
    """USD 上限を渡せる起動では invocation.Invocation.budget.limit_usd を写す。"""

    # 実行時だけ使う。保存用の代入値と、報告された 0 を区別する。
    # 課金に必要な使用量の状態を表す usage_incomplete とは独立する。
    output_tokens_reported: bool = False

    @property
    def reported_output_tokens(self) -> int | None:
        return self.output_tokens if self.output_tokens_reported else None


@dataclass(frozen=True)
class RunBudget:
    """1 回の起動のモデルと上限額と、次の一往復の余裕を引くか。いつも一緒に動くので組で持つ。"""

    model: str
    max_budget_usd: float
    # 真なら、CLI に渡す上限から次の一往復の余裕を引く（cli_budget_usd）
    reserve_margin: bool
    # 原則の番号ごとの組。図の形の方針の実行だけが持ち、他は None
    principles: "Mapping[str, RunBudget] | None" = None
    # 出力の見込みのトークン数。値のある組は、課金に合わせたトークン数（2.25 バイト / トークン）
    # と単価で起動の費用を見積もる。方針の図の形は応答 1 回分、実装とセキュリティは最後の一往復分。
    # None の組は入力だけの見積もりのまま
    output_allowance_tokens: int | None = None
    reference: "RunBudget | None" = None
    # 既存の分割計画は金額が同じ予算を同一視する。明示の有無は単価差の補正にだけ使う
    explicit_limit: bool = dataclass_field(default=False, compare=False)
    price_launch: Callable[[int, int | None], InputCost] | None = None

    @property
    def counts_output(self) -> bool:
        """費用に出力の見込みを含めるか。"""
        return self.output_allowance_tokens is not None

    def prompt_tokens(self, prompt_bytes: int) -> int:
        """プロンプトのバイト数から、この組が検査と見積もりに使うトークン数。"""
        if not self.counts_output:
            return estimate_input_tokens(prompt_bytes)
        return billed_input_tokens(prompt_bytes)

    def launch_cost(self, prompt_tokens: int) -> "InputCost":
        """起動の費用の見込み。出力の見込みのある組は書き込みに出力を足し、None の組は入力だけ。"""
        if self.price_launch is not None:
            return self.price_launch(prompt_tokens, self.output_allowance_tokens)
        if self.output_allowance_tokens is None:
            return input_cost_usd(self.model, prompt_tokens)
        return billed_launch_cost(self.model, prompt_tokens, self.output_allowance_tokens)

    def for_principle(self, number: str) -> "RunBudget":
        """原則の起動に使う組。表に無ければ自分自身。"""
        if self.principles is None or number not in self.principles:
            return self
        return self.principles[number]

    def effective_limit(self, prompt_tokens: int, cost: InputCost) -> float:
        """既定の上限にだけ、基準単価から増えた分を足す。"""
        if self.explicit_limit or self.reference is None or cost.assumed_price:
            return self.max_budget_usd
        baseline = self.reference.launch_cost(prompt_tokens)
        if baseline.assumed_price:
            return self.max_budget_usd
        increase = Decimal(str(cost.usd)) - Decimal(str(baseline.usd))
        return float(Decimal(str(self.max_budget_usd)) + max(Decimal(0), increase))

    def cli_usd(self, prompt_tokens: int, limit_usd: float | None = None) -> float | None:
        if limit_usd is None:
            limit_usd = self.effective_limit(prompt_tokens, self.launch_cost(prompt_tokens))
        # 最後の一往復の出力を引くのは、余裕を引く組で出力の見込みのあるものだけ
        output_tokens = self.output_allowance_tokens if self.reserve_margin else None
        return cli_budget_usd(self.model, prompt_tokens, limit_usd, output_tokens)

    def stopping_reference(self, prompt_tokens: int) -> "RunBudget | None":
        reference = self.reference
        if reference is None or self.explicit_limit:
            return None
        return reference if reference.input_stops_run(prompt_tokens) else None

    def input_stops_run(self, prompt_tokens: int) -> bool:
        """プロンプトの大きさから見積もった費用で、その起動を止めるか。

        実行前の検査と見積もりが、止めの判定をここから引く。

        reserve_margin が偽の組は、launch_cost（出力の見込みの無い組は入力だけの費用）が
        上限以上のときに止める。真で出力の見込みのある組は、launch_cost が CLI に渡す上限以上の
        ときに止め、見込みの無い組は、CLI に渡す上限が下限を割るときに止める。
        """
        if self.stopping_reference(prompt_tokens) is not None:
            return True
        cost = self.launch_cost(prompt_tokens)
        limit = self.effective_limit(prompt_tokens, cost)
        if not self.reserve_margin:
            return cost.usd >= limit
        remaining = self.cli_usd(prompt_tokens, limit)
        return remaining is None or (self.counts_output and cost.usd >= remaining)


@dataclass(frozen=True)
class RunSettings:
    """1 回の実行の全ての起動が共有する設定。Invocation はここから `invocation` で作る。

    model と effort を持つ Invocation をこの経路以外で組み立てると、書き忘れた effort が
    黙って既定の挙動になる。
    """

    # モデルと上限と余裕の扱いは組で持つ。走らせる前の検査（skills/input_budget）も
    # 同じ組から決めるので、検査と CLI に渡す上限が食い違わない。
    budget: RunBudget
    # None の群は --effort を渡さず、Claude Code CLI の既定に任せる
    effort: Effort | None
    invoke: Invoke
    # 往復の上限。None の実行は --max-turns を渡さない
    max_turns: int | None = None
    has_spending_limit: bool = True  # 上流 CLI で USD 上限を強制できるか
    allow_tools: bool = True
    reference_mcp: tuple[StdioServer, ...] = ()
    denied_read_paths: frozenset[str] = frozenset()
    native_tools: bool = True
    # モデルの読み取り許可とは別に、jigane の根拠照合を提示済み資料に限定する。
    static_verification: bool = False

    def invocation(  # noqa: PLR0913 同じ起動用の本文バイト数を再利用する
        self,
        *,
        prompt: str,
        json_schema: dict[str, Any],
        working_directory: Path,
        tools: tuple[str, ...] = ("Read",),
        mcp_configs: tuple[Path, ...] = (),
        allowed_mcp_tools: tuple[str, ...] = (),
        mcp_server_names: tuple[str, ...] = (),
        prompt_bytes: int | None = None,
    ) -> Invocation:
        """self.budget.reserve_margin が偽なら、CLI に上限そのものを渡す（余裕を引かない）。"""
        enabled_tools = tools if self.allow_tools else ()
        return Invocation(
            prompt=prompt,
            json_schema=json_schema,
            working_directory=working_directory,
            budget=self._launch_budget(prompt, prompt_bytes),
            model=self.budget.model,
            tools=enabled_tools if self.native_tools else (),
            effort=self.effort,
            mcp_configs=mcp_configs,
            allowed_mcp_tools=allowed_mcp_tools,
            max_turns=self.max_turns,
            reference_mcp=self.reference_mcp,
            mcp_server_names=mcp_server_names,
            read_scope=(
                invocation_types.ReadScope(working_directory, self.denied_read_paths)
                if "Read" in enabled_tools
                else None
            ),
        )

    def _launch_budget(self, prompt: str, prompt_bytes: int | None) -> LaunchBudget:
        budget = self.budget
        limit = budget.max_budget_usd
        if not self.has_spending_limit or (not budget.reserve_margin and budget.reference is None):
            return LaunchBudget(limit_usd=limit, cli_usd=limit)
        size = len(prompt.encode("utf-8")) if prompt_bytes is None else prompt_bytes
        tokens = budget.prompt_tokens(size)
        limit = budget.effective_limit(tokens, budget.launch_cost(tokens))
        reduced = budget.cli_usd(tokens, limit) if budget.reserve_margin else limit
        # 上限に合わない入力は事前検査で止める。検査を経ない起動でも余裕を戻さない
        cli_usd = reduced if reduced is not None else limit * MIN_CLI_BUDGET_FRACTION
        return LaunchBudget(limit_usd=limit, cli_usd=cli_usd)


# claude の標準出力は信頼しない入力なので、読む前に入れ子の深さを数えて上限で拒む
_MAX_OUTPUT_NESTING = 200

# HTTP の状態の数字は、金額や小数の一部（0.429、0.4291）に当たらないよう、前後に数字と小数点が
# 続かない 3 桁に限り、さらに「status」「HTTP」「error」の直後か、状態の名前の直前にあるものだけ
# を読む。
_STATUS = r"(?<![\d.])(429|5\d\d)(?!\d|\.\d)"
_HTTP_STATUS_PATTERNS = (
    re.compile(rf"\b(?:status|http|error)(?:\s+code)?\s*[:=]?\s*{_STATUS}", re.IGNORECASE),
    re.compile(
        rf"{_STATUS}\s+(?:too many requests|internal server error|bad gateway|service unavailable"
        r"|gateway time-?out|overloaded)",
        re.IGNORECASE,
    ),
)
_KEYWORD_KINDS: tuple[tuple[re.Pattern[str], FailureKind], ...] = (
    (re.compile(r"overloaded", re.IGNORECASE), FailureKind.OVERLOADED),
    (re.compile(r"rate[ _-]?limit|too many requests", re.IGNORECASE), FailureKind.RATE_LIMIT),
    (re.compile(r"timed? ?out|ETIMEDOUT|タイムアウト", re.IGNORECASE), FailureKind.TIMEOUT),
    (re.compile(r"ECONNRESET|ECONNREFUSED", re.IGNORECASE), FailureKind.CONNECTION),
    (
        re.compile(r"temporarily unavailable|service unavailable", re.IGNORECASE),
        FailureKind.SERVER_ERROR,
    ),
)


def classify_failure_text(text: str) -> FailureKind:
    """失敗の種類を本文から読む。

    claude は種類を構造で返さず、
    標準エラーや is_error の文にだけ書く。

    本文から種類を引くのはこの関数の一か所に限る。投げる地点が構造から決められる種類
    （タイムアウト、上限の超過、出力の形の不正）はここを通さない。
    """
    for status_pattern in _HTTP_STATUS_PATTERNS:
        match = status_pattern.search(text)
        if match is not None:
            if match.group(1) == "429":
                return FailureKind.RATE_LIMIT
            return FailureKind.OVERLOADED if match.group(1) == "529" else FailureKind.SERVER_ERROR
    for pattern, kind in _KEYWORD_KINDS:
        if pattern.search(text):
            return kind
    return FailureKind.OTHER


def _cost(payload: dict[str, Any] | None) -> Cost:
    if payload is not None and "total_cost_usd" in payload:
        return Measured(float(payload["total_cost_usd"]))
    return Unreported()


def _schema_for_cli(schema: dict[str, Any]) -> dict[str, Any]:
    # Claude Code CLI の検証器は Draft 2020-12 のメタスキーマを解決できず、
    # $schema を含むスキーマを不正として起動に失敗する（2.1.292 で実測）
    return {key: value for key, value in schema.items() if key not in ("$schema", "$id")}


# gh が資格情報として読む変数（gh help environment の一覧）。レビュアーは読み取りの道具だけを
# 持つ前提だが、書き込みの資格情報をプロセスに存在させないため、子の環境から除く。
REVIEWER_STRIPPED_ENVIRONMENT_VARIABLES = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
    }
)


CLAUDEAI_MCP_SWITCH = "ENABLE_CLAUDEAI_MCP_SERVERS"
NONESSENTIAL_TRAFFIC_SWITCH = "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"


def reviewer_environment(
    parent: dict[str, str] | os._Environ[str] | None = None,
) -> dict[str, str]:
    source = os.environ if parent is None else parent
    # Windows の環境変数名は大文字小文字を区別しないため、大文字にそろえて照らす。
    environment = {
        name: value
        for name, value in source.items()
        if name.upper() not in REVIEWER_STRIPPED_ENVIRONMENT_VARIABLES
    }
    # claude.ai のコネクタを子の起動に載せない。--strict-mcp-config と二重に止める
    environment[CLAUDEAI_MCP_SWITCH] = "false"
    # 使用の統計、誤りの報告、自動の更新などの付随の送信を止める。利用者の環境に別の値があっても
    # 1 にする。止めていると文書（docs/data-destinations.md）に書くため、値を利用者に委ねない
    environment[NONESSENTIAL_TRAFFIC_SWITCH] = "1"
    return environment


MCP_RESOURCE_TOOLS = claude_mcp.MCP_RESOURCE_TOOLS


CLAUDE_BINARY_ENVIRONMENT = process.REVIEW_EXECUTABLE_ENVIRONMENT
CLAUDE_NATIVE_INSTALL_URL = "https://code.claude.com/docs/en/setup#install-on-native-windows"


# claude-haiku-5-5 を知らない版は費用を誤って見積もり、上限で止まる。2.1.308 で正しいことを確かめた
MINIMUM_CLAUDE_VERSION = (2, 1, 308)
_CLAUDE_VERSION = re.compile(r"\s*(\d+)\.(\d+)\.(\d+)")
_CLAUDE_VERSION_TIMEOUT_SECONDS = 60
# 版を確かめ終えた claude の絶対パス。確かめは実体ごとにプロセスで一度だけ行う
_checked_claude_binaries: set[str] = set()
_checked_claude_lock = threading.Lock()


def run_claude_resolved(
    args: list[str],
    **kwargs: Any,  # noqa: ANN401 subprocess.run の引数を、呼び出し側が選んだまま渡す
) -> subprocess.CompletedProcess[str]:
    """版を照会し、同じ Claude Code の実行ファイルでレビューを起動する。

    claude の実体を一度だけ解き、その実体の版を確かめてから、同じ実体で起動する。
    外からの呼び出しは ast-grep の規則が落とす。
    """
    launched = _resolve_claude(args, kwargs.get("env"))
    with _checked_claude_lock:
        if launched[0] not in _checked_claude_binaries:
            _require_claude_version(launched[0], kwargs)
            _checked_claude_binaries.add(launched[0])
    return process._run_resolved(launched, **kwargs)  # noqa: SLF001 起動口を静的に検査する


def _resolve_claude(args: list[str], env: dict[str, str] | None) -> list[str]:
    """先頭を claude の実体の絶対パスにした argv。版の確かめと起動に同じ実体を使うため。"""
    # 引数ごと解く。cmd.exe を通る実体の断りは引数を見るため、版の確かめより先に効かせる
    remedy = (
        "Claude Code の公式のインストーラで claude.exe を入れ直してください"
        f"（手順: {CLAUDE_NATIVE_INSTALL_URL}）"
    )
    resolved = process.resolve_command(args, env, unsafe_script_remedy=remedy)
    if process.is_windows():
        return resolved
    # リンクの先ではなく、PATH で見つけた名前のまま起動する
    return [str(Path(resolved[0]).absolute()), *resolved[1:]]


def _require_claude_version(binary: str, kwargs: dict[str, Any]) -> None:
    """古い、または版を読み取れない claude を起動させない。版の文字列は claude の自己申告。"""
    command = [binary, "--version"]
    try:
        completed = process._run_resolved(  # noqa: SLF001 版の照会も同じ起動口を使う
            command,
            cwd=kwargs.get("cwd"),
            env=kwargs.get("env"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_CLAUDE_VERSION_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        completed = None
    match = None if completed is None else _CLAUDE_VERSION.match(completed.stdout or "")
    if completed is None or completed.returncode != 0 or match is None:
        shown = "応答がありません" if completed is None else (completed.stdout or completed.stderr)
        raise CommandError(
            command,
            f"Claude Code の版を読み取れないため起動しません（{shown.strip()[-200:]}）。"
            "`claude --version` が版を返すことを確かめ、2.1.308 以降を入れてください",
        )
    version = tuple(int(part) for part in match.groups())
    if version < MINIMUM_CLAUDE_VERSION:
        shown = ".".join(str(part) for part in version)
        raise CommandError(
            command,
            f"Claude Code {shown} は jigane の使うモデルの費用を誤って見積もることがあるため、"
            "起動しません。2.1.308 以降へ上げてください",
        )


def claude_binary() -> str:
    """起動する claude の実行ファイル。JIGANE_CLAUDE_BINARY を読む唯一の口。

    空や未設定は "claude"。確かめでは偽の claude（scripts/fake_claude.py）に向け、
    本物の起動を構造で防ぐ。絶対パスに限る。相対パスは作業ディレクトリ次第で別の実体を
    指すため、誤りとして断る。
    """
    replaced = os.environ.get(CLAUDE_BINARY_ENVIRONMENT)
    if not replaced:
        return "claude"
    path_type = PureWindowsPath if is_windows() else PurePosixPath
    absolute = path_type(replaced).is_absolute()
    if not absolute:
        raise CommandError(
            [replaced],
            f"{CLAUDE_BINARY_ENVIRONMENT} は絶対パスで指定する（相対パスは受けない）: {replaced}",
        )
    return replaced


def has_managed_login() -> bool:
    """レビューと同じ認証環境で、組織の Claude Code ログインを確認する。"""
    try:
        result = run_claude_resolved(
            [claude_binary(), "--restricted", "auth", "status"],
            env=reviewer_environment(),
            input="",
            capture_output=True,
            encoding="utf-8",
            timeout=5,
            check=False,
        )
        if result.returncode:
            return False
        status = loads_bounded(result.stdout, 8)
    except (OSError, CommandError, subprocess.TimeoutExpired, ValueError):
        return False
    return (
        isinstance(status, dict)
        and status.get("loggedIn") is True
        and status.get("authMethod") == "claude.ai"
        and status.get("subscriptionType") in ("team", "enterprise")
    )


def secret_read_denials() -> list[str]:
    """作業ディレクトリの直下と任意の深さの両方で、秘密のファイルの Read を拒む規則。"""
    return [
        f"Read({prefix}{pattern})"
        for pattern in (*SECRET_FILE_PATTERNS, ".git", ".git/**", ".claude/worktrees/**")
        for prefix in ("./", "**/")
    ]


_GITIGNORE_LITERAL_ESCAPES = str.maketrans({char: "\\" + char for char in "\\*?[] "})


def _absolute_read_denial(path: PurePath) -> str:
    # Claude Code は Windows のドライブを /c/ の形に変換して照合する。
    if isinstance(path, PureWindowsPath) and path.drive.endswith(":"):
        absolute = f"/{path.drive[-2].lower()}/{path.relative_to(path.anchor).as_posix()}"
    else:
        absolute = path.as_posix()
    # // はファイルシステムの根に固定する。インライン設定でも設定元に依存しない。
    return f"Read(/{absolute.translate(_GITIGNORE_LITERAL_ESCAPES)})"


def build_command(invocation: Invocation) -> list[str]:
    denials = secret_read_denials()
    if (scope := invocation.read_scope) is not None and scope.excluded_paths:
        root = scope.root.resolve()
        denials.extend(_absolute_read_denial(root / path) for path in sorted(scope.excluded_paths))
    # プロンプトは引数に入れない。標準入力で渡す（run を参照）
    command = [
        claude_binary(),
        "--restricted",
        # --restricted だけでは作業ディレクトリの .env を Read で読めるため、deny で塞ぐ。
        # deny は作業ディレクトリの下にしか当たらないので、外の読み取りは
        # blockReadsOutsideWorkingDirectories（Claude Code 2.1.257 以降）で拒む。
        # includeGitInstructions は、Claude Code が要求に足すリポジトリの状態の節
        # （利用者名、枝、状態、直近のコミットの件名）を切る
        "--settings",
        json.dumps(
            {
                "permissions": {
                    "deny": denials,
                    "blockReadsOutsideWorkingDirectories": True,
                },
                "includeGitInstructions": False,
                **(
                    {
                        "allowedMcpServers": [
                            {"serverName": name} for name in invocation.mcp_server_names
                        ]
                    }
                    if invocation.mcp_configs
                    else {}
                ),
            }
        ),
        "-p",
        "--tools",
        ",".join(invocation.tools),
        "--output-format",
        "stream-json" if invocation.mcp_configs else "json",
        "--json-schema",
        json.dumps(_schema_for_cli(invocation.json_schema), ensure_ascii=False),
        "--model",
        invocation.model,
        "--max-budget-usd",
        str(invocation.budget.cli_usd),
    ]
    if invocation.effort is not None:
        command += ["--effort", invocation.effort]
    if invocation.max_turns is not None:
        command += ["--max-turns", str(invocation.max_turns)]
    # 利用者の設定と claude.ai のコネクタの MCP を混ぜない。混ざると、その道具の説明が
    # 文脈に入り、遅い接続でキャッシュが外れて金額が膨らむ。渡した設定だけを読ませる
    command.append("--strict-mcp-config")
    if invocation.mcp_configs:
        command += ["--verbose", "--no-session-persistence", "--setting-sources", ""]
        # --restricted と設定元の空指定で利用者・作業木の許可リストを混ぜない。
        command += ["--mcp-config", *map(str, invocation.mcp_configs)]
        if invocation.allowed_mcp_tools:
            command += ["--allowedTools", ",".join(invocation.allowed_mcp_tools)]
    return command


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def failure_record(
    payload: dict[str, Any] | None,
    limit_usd: float,
    started_at: str,
    model: str | None = None,
) -> InvocationRecord:
    """失敗した起動の記録。

    金額が報告されない失敗（タイムアウト、出力が JSON でない）は、上限の額で代える。
    使った額の上界で、過少に数えない。上限は最後の一往復の分だけ超えうるので、
    代用の額は厳密な上界ではない。
    結果が往復ゼロ、トークンゼロで額も無いときだけは、API を呼ぶ前に止まったので課金なしとする。
    """
    record = parse_record(payload or {}, limit_usd, started_at, model)
    if _stopped_before_api(payload, record):
        return replace(record, cost=NotCharged())
    return replace(record, cost=with_limit(record.cost, limit_usd))


def _stopped_before_api(payload: dict[str, Any] | None, record: InvocationRecord) -> bool:
    # 欄が無い結果は往復の有無が分からないので含めない。num_turns を明示するものだけを見る
    if payload is None or "total_cost_usd" in payload or payload.get("num_turns") != 0:
        return False
    return (
        record.input_tokens
        + record.cache_read_input_tokens
        + record.cache_creation_input_tokens
        + record.output_tokens
        == 0
    )


def parse_record(
    payload: dict[str, Any],
    limit_usd: float,
    started_at: str,
    model: str | None = None,
) -> InvocationRecord:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    output_tokens = invocation_types.reported_output_tokens(usage)
    return InvocationRecord(
        input_tokens=usage.get("input_tokens", 0),
        output_tokens=output_tokens or 0,
        cache_read_input_tokens=usage.get("cache_read_input_tokens", 0),
        cache_creation_input_tokens=usage.get("cache_creation_input_tokens", 0),
        cost=_cost(payload),
        duration_ms=payload.get("duration_ms", 0),
        num_turns=payload.get("num_turns", 0),
        is_error=bool(payload.get("is_error", False)),
        terminal_reason=payload.get("terminal_reason"),
        permission_denials=len(payload.get("permission_denials") or []),
        started_at=started_at,
        max_budget_usd=limit_usd,
        model=model,
        output_tokens_reported=output_tokens is not None,
    )


FAILURE_REASON_LIMIT = 500


def _tail(text: str) -> str:
    flat = " ".join(text.split())
    if len(flat) <= FAILURE_REASON_LIMIT:
        return flat
    return "…" + flat[-FAILURE_REASON_LIMIT:]


def _failure_reason(completed: subprocess.CompletedProcess[str]) -> str:
    """失敗した起動の理由。標準エラーの末尾に、標準出力の末尾を添える。

    --output-format json の claude は、失敗の理由を標準エラーではなく標準出力の JSON
    （subtype と result）に書くことがある。読めればその二つを、読めなければ生の末尾を添える。
    """
    parts = [_tail(completed.stderr)] if completed.stderr.strip() else []
    stdout = completed.stdout.strip()
    if stdout:
        try:
            payload = loads_bounded(stdout, _MAX_OUTPUT_NESTING, strict=False)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            reasons = [str(payload[key]) for key in ("subtype", "result") if payload.get(key)]
            parts.append(_tail(" ".join(reasons)) if reasons else _tail(stdout))
        else:
            parts.append(_tail(stdout))
    return " / ".join(parts) if parts else "標準エラーと標準出力が空です"


def _stdout_payload(stdout: str) -> dict[str, Any] | None:
    # JSON として読めない出力は subtype も金額も無い扱いにし、本文での分類に任せる
    try:
        payload = loads_bounded(stdout, _MAX_OUTPUT_NESTING, strict=False)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _is_error_kind(subtype: object, text: str) -> FailureKind:
    # 費用と往復の上限は subtype の値で決まる。それ以外の理由は本文から読むしかない
    if subtype == "error_max_budget_usd":
        return FailureKind.BUDGET_EXCEEDED
    if subtype == "error_max_turns":
        return FailureKind.TURNS_EXCEEDED
    return classify_failure_text(text)


def _mcp_payload(
    completed: subprocess.CompletedProcess[str], invocation: Invocation, started_at: str
) -> tuple[dict[str, Any], claude_mcp.McpOutput]:
    observed = claude_mcp.inspect_output(
        completed.stdout, _MAX_OUTPUT_NESTING, invocation.mcp_server_names
    )
    payload = observed.result
    if observed.failure is not None:
        message, kind = observed.failure, FailureKind.MCP_RESPONSE
    elif observed.invalid_stream or (payload is None and completed.returncode == 0):
        message, kind = (
            "Claude Code の MCP 実行の結果を確認できませんでした",
            FailureKind.BAD_OUTPUT,
        )
    elif payload is not None and completed.returncode == 0 and not payload.get("is_error"):
        return {**payload, "terminal_reason": None}, observed
    else:
        result = payload or {}
        status = result.get("api_error_status")
        kind = _is_error_kind(
            result.get("subtype"), f"status {status}" if type(status) is int else ""
        )
        message = "Claude Code の MCP 付き起動が失敗しました"
        if completed.returncode:
            message += f"（終了コード {completed.returncode}）"
    # MCP の出力には設定値や資料が含まれうる。失敗理由は固定文にし、費用と使用量を残す。
    record = failure_record(payload, invocation.budget.limit_usd, started_at, invocation.model)
    raise ClaudeInvocationError(
        message,
        replace(
            record,
            is_error=True,
            terminal_reason=None,
            mcp_started_servers=observed.started_servers,
            mcp_read_servers=observed.read_servers,
        ),
        kind,
    )


def _json_payload(
    completed: subprocess.CompletedProcess[str], invocation: Invocation, started_at: str
) -> dict[str, Any]:
    if completed.returncode != 0:
        reason = _failure_reason(completed)
        failed_payload = _stdout_payload(completed.stdout)
        raise ClaudeInvocationError(
            f"claude の終了コードが {completed.returncode} でした: {reason}",
            # 上限での失敗は終了コードが 0 でないことがあり、標準出力の結果に使った額が入る
            failure_record(
                failed_payload, invocation.budget.limit_usd, started_at, invocation.model
            ),
            _is_error_kind(
                None if failed_payload is None else failed_payload.get("subtype"), reason
            ),
        )
    try:
        # 出力の文字列に制御文字が生で入りうるため strict=False で読む。
        payload = loads_bounded(completed.stdout, _MAX_OUTPUT_NESTING, strict=False)
    except ValueError as error:
        message = (
            f"出力の JSON の入れ子が深すぎます（上限 {_MAX_OUTPUT_NESTING} 段）"
            if isinstance(error, JsonTooDeepError)
            else f"出力が JSON ではありません: {error}"
        )
        raise ClaudeInvocationError(
            message,
            failure_record(None, invocation.budget.limit_usd, started_at, invocation.model),
            FailureKind.BAD_OUTPUT,
        ) from error
    if not isinstance(payload, dict):
        raise ClaudeInvocationError(
            "出力が JSON オブジェクトではありません",
            failure_record(None, invocation.budget.limit_usd, started_at, invocation.model),
            FailureKind.BAD_OUTPUT,
        )
    return payload


def run(
    invocation: Invocation,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = run_claude_resolved,
    timeout_seconds: int = 900,
) -> InvocationResult:
    # 親の環境を受け継ぐ。ログイン済みの認証と CLAUDE_CODE_OAUTH_TOKEN を子に渡すため。
    # ただし GitHub の資格情報は除く（REVIEWER_STRIPPED_ENVIRONMENT_VARIABLES）。
    # プロンプトは標準入力で渡す。差分や PR の本文を含むプロンプトが、Windows の
    # コマンドラインの長さの上限（約 32,767 文字）を超えうるため。-p に位置引数が
    # 無ければ標準入力を読むことを、claude 2.1.292 で実測した。
    started_at = now_iso()
    with_mcp = bool(invocation.mcp_configs)
    capture = (
        {"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}
        if with_mcp
        else {"capture_output": True}
    )
    try:
        completed = runner(
            build_command(invocation),
            input=invocation.prompt,
            cwd=invocation.working_directory,
            env=reviewer_environment(),
            text=True,
            encoding="utf-8",
            timeout=timeout_seconds,
            check=False,
            **capture,
        )
    except FileNotFoundError as error:
        command = build_command(invocation)
        failure = launch_failure(command[:1], invocation.working_directory, error)
        if failure is None:
            raise
        raise failure from error
    except subprocess.TimeoutExpired as error:
        failed = failure_record(None, invocation.budget.limit_usd, started_at, invocation.model)
        if with_mcp:
            observed = claude_mcp.inspect_before_timeout(
                error.stdout, _MAX_OUTPUT_NESTING, invocation.mcp_server_names
            )
            failed = replace(
                failed,
                mcp_started_servers=observed.started_servers,
                mcp_read_servers=observed.read_servers,
            )
        raise ClaudeInvocationError(
            f"claude が {timeout_seconds} 秒でタイムアウトしました",
            failed,
            FailureKind.TIMEOUT,
        ) from (None if with_mcp else error)
    except UnicodeDecodeError:
        if not with_mcp:
            raise
        raise ClaudeInvocationError(
            "Claude Code の MCP 実行の出力が UTF-8 ではありません",
            replace(
                failure_record(None, invocation.budget.limit_usd, started_at, invocation.model),
                mcp_started_servers=(),
                mcp_read_servers=(),
            ),
            FailureKind.BAD_OUTPUT,
        ) from None
    read_servers = None
    started_servers = None
    if with_mcp:
        payload, observed = _mcp_payload(completed, invocation, started_at)
        read_servers = observed.read_servers
        started_servers = observed.started_servers
    else:
        payload = _json_payload(completed, invocation, started_at)
    record = parse_record(payload, invocation.budget.limit_usd, started_at, invocation.model)
    if record.is_error:
        # subtype と result に失敗の理由（過負荷、上限の超過など）が書かれる
        reasons = [str(payload[key]) for key in ("subtype", "result") if payload.get(key)]
        detail = f": {_tail(' '.join(reasons))}" if reasons else ""
        raise ClaudeInvocationError(
            f"claude が is_error を返しました{detail}",
            failure_record(payload, invocation.budget.limit_usd, started_at, invocation.model),
            _is_error_kind(payload.get("subtype"), " ".join(reasons)),
        )
    structured_output = payload.get("structured_output")
    if not isinstance(structured_output, dict):
        raise ClaudeInvocationError(
            "structured_output がありません",
            replace(
                failure_record(payload, invocation.budget.limit_usd, started_at, invocation.model),
                mcp_started_servers=started_servers,
                mcp_read_servers=read_servers,
            ),
            FailureKind.BAD_OUTPUT,
        )
    return InvocationResult(
        structured_output=structured_output,
        record=replace(record, mcp_started_servers=started_servers, mcp_read_servers=read_servers),
    )


def normalize_path(path: str, working_directory: Path) -> str | None:
    # CLI は絶対パスを返すことがある。作業ディレクトリの外は
    # 指摘から外すため None にする。
    windows = PureWindowsPath(path)
    if windows.drive:
        # ドライブ名の付いたパス（`C:\x`、`C:/x`）や UNC は PurePosixPath では絶対と
        # 見なされず、相対のまま作業ディレクトリの外を指しうる。作業ディレクトリの
        # 配下のときだけ相対へ直す。
        windows_bases = {
            PureWindowsPath(str(working_directory)),
            PureWindowsPath(str(working_directory.resolve())),
        }
        windows_relative = next(
            (windows.relative_to(base) for base in windows_bases if windows.is_relative_to(base)),
            None,
        )
        if windows_relative is None:
            return None
        path = windows_relative.as_posix()
    candidate = PurePosixPath(path.replace("\\", "/"))
    if candidate.is_absolute():
        # macOS の /tmp と /private/tmp のように、CLI が返すパスと作業ディレクトリの
        # 表記が symlink の解決の有無で食い違うため、両方の表記と照らす。
        bases = {
            PurePosixPath(working_directory.as_posix()),
            PurePosixPath(working_directory.resolve().as_posix()),
        }
        relative = next(
            (candidate.relative_to(base) for base in bases if candidate.is_relative_to(base)),
            None,
        )
        if relative is None:
            return None
        candidate = relative
    parts: list[str] = []
    for part in candidate.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(part)
    if not parts:
        return None
    return PurePosixPath(*parts).as_posix()


# CLI は --max-budget-usd を往復の合間にしか確かめないので、最後の一往復の分だけ上限を超えうる。
# そこで CLI へ渡す値は、上限から最後の一往復の見込みを引いた値にする。それでも超えることはある。
# 最後の一往復は、文脈の全部をキャッシュの読み出しで読み直し、応答を出力する。
# output_tokens のある組は、プロンプトのトークン × 読み出しの単価に、
# その出力 × 出力の単価を足した額を引く。
# 無い組（設計）は、プロンプトのトークン × 入力の単価を引く。
# プロンプトの大きさは道具で読む分を含まない下限なので、引く額は不足しうる。
# 引いた値が上限のこの割合を割るときは、予算がほとんど残らず走らせる意味が無いので、
# 走らせる前の検査で止める。
MIN_CLI_BUDGET_FRACTION = 0.5


def cli_budget_usd(
    model: str,
    prompt_tokens: int,
    max_budget_usd: float,
    output_tokens: int | None = None,
) -> float | None:
    """CLI に渡す上限。引いた値が下限を割るときは None で、その起動は走らせない。"""
    if output_tokens is None:
        reserve = input_cost_usd(model, prompt_tokens).usd
    else:
        tier, _ = tier_prices(model, prompt_tokens)
        reserve = (prompt_tokens * tier.cache_read + output_tokens * tier.output) / 1_000_000
    budget = max_budget_usd - reserve
    if budget < max_budget_usd * MIN_CLI_BUDGET_FRACTION:
        return None
    return budget

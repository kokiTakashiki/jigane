"""レビューエージェントの起動口を選ぶ。"""

import logging
import os
import shlex
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from jigane.groups.definitions import LAST_ROUND_TRIP_OUTPUT_TOKENS, PRINCIPLE_RUNS, GroupId
from jigane.groups.policy_runs import PolicyRole, PolicyShape
from jigane.llm_runs import claude, claude_mcp, codex, codex_mcp, pricing, windows_mcp_acl
from jigane.llm_runs.defaults import codex_preflight_budget
from jigane.llm_runs.invocation import Invocation, InvocationResult, Invoke

MCP_CONFIG_DIRECTORY = "mcp-claude"
MCP_CONFIG_FILE = "mcp.json"  # 移行元の名前
CODEX_MCP_DIRECTORY = "mcp-codex"
_CLAUDE_MIGRATION = (
    f"旧 {MCP_CONFIG_FILE} の登録を "
    f"{MCP_CONFIG_DIRECTORY}/<名前>.json にサーバごとに移してください"
)
_CODEX_MIGRATION = "信頼できる stdio 実行ファイルを mcp-codex/<名前> として登録してください"
LOGGER = logging.getLogger("jigane.skills.mcp")  # 既存の権限警告の出どころを保つ
McpReferenceServer = codex_mcp.StdioServer
ResolveExecutable = Callable[[Path, str], Path]


class SecurityConfigError(Exception):
    pass


@dataclass(frozen=True)
class McpBinding:
    config_paths: tuple[Path, ...] = ()
    reference_servers: tuple[McpReferenceServer, ...] = ()
    allowed_tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class UsageDisclosure:
    cli_auth: str
    login_command: str
    auth_notice: str
    spending_limit_notice: str


@dataclass(frozen=True)
class Disclosure:
    command: str
    data_flow: str
    mcp_notice: str
    has_spending_limit: bool
    isolation: tuple[str, ...] = ()
    mcp_data_flow: tuple[str, ...] = ()
    model_and_billing: tuple[str, ...] = ()
    usage: UsageDisclosure | None = None


@dataclass(frozen=True)
class PricedLaunch:
    model: codex.Model
    prompt_bytes: int
    input_tokens: int
    input_usd: float
    input_with_boundary_usd: float
    total_nanos: int


@dataclass(frozen=True)
class LaunchPricing:
    """上流から報告される使用量の USD 換算に対応した、起動ごとの見積もり。"""

    boundary_bytes: int
    mcp_tokens: int

    def price(
        self, size: int, role: PolicyRole | None, principle: str | None, group: GroupId | None
    ) -> PricedLaunch:
        model = codex.model_for(role, principle, discovery_group=group)
        tokens = pricing.estimate_input_tokens(size)
        with_boundary = pricing.estimate_input_tokens(size + self.boundary_bytes)
        return PricedLaunch(
            model,
            size,
            tokens,
            tokens * model.input_price / pricing.NANOS_PER_USD,
            with_boundary * model.input_price / pricing.NANOS_PER_USD,
            model.estimate_nanos(
                with_boundary + self.mcp_tokens, model.expected_output_tokens + self.mcp_tokens
            ),
        )

    @staticmethod
    def default_model(group: GroupId) -> codex.Model:
        return codex.model_for(None, None, discovery_group=group)

    @staticmethod
    def stops_launch(
        budget: claude.RunBudget,
        size: int,
        shape: PolicyShape | None,
        principle: str | None,
        group: GroupId | None,
    ) -> bool:
        basis = codex_preflight_budget(
            budget, shape=shape, principle=principle, discovery_group=group
        )
        return basis.input_stops_run(basis.prompt_tokens(size))


class AgentAdapter(Protocol):
    @property
    def has_spending_limit(self) -> bool: ...
    def launch_pricing(self, mcp_count: int) -> LaunchPricing | None: ...
    def invoke(self, request: Invocation, /) -> InvocationResult: ...
    def principle_numbers(self) -> frozenset[str]: ...
    def check_platform(self) -> None: ...
    def check_auth(self) -> None: ...
    def managed_hook_notice(self) -> tuple[str, ...]: ...
    def review_budget(self, budget: claude.RunBudget) -> claude.RunBudget: ...
    def disclosure(
        self, group: GroupId, principles: tuple[str, ...], role: PolicyRole | None
    ) -> Disclosure: ...
    def run_settings(
        self, settings: claude.RunSettings, role: PolicyRole | None
    ) -> claude.RunSettings: ...
    def bind_mcp(
        self, names: tuple[str, ...], home: Path, resolve_executable: ResolveExecutable
    ) -> tuple[Path, ...]: ...
    def mcp_launch_options(
        self, names: tuple[str, ...], paths: tuple[Path, ...]
    ) -> McpBinding: ...


@dataclass(frozen=True)
class _LaunchAdapter:
    invoke: Invoke
    codex_cli: bool

    @property
    def has_spending_limit(self) -> bool:
        return not self.codex_cli

    def launch_pricing(self, mcp_count: int) -> LaunchPricing | None:
        if not self.codex_cli:
            return None
        return LaunchPricing(
            len(codex.review_boundary(uses_mcp=bool(mcp_count)).encode("utf-8")),
            mcp_count * LAST_ROUND_TRIP_OUTPUT_TOKENS,
        )

    def check_platform(self) -> None:
        if self.codex_cli and not codex.platform_supported():
            raise ValueError("Codex は macOS と Linux に対応しています")

    def check_auth(self) -> None:
        if self.codex_cli:
            codex.check_chatgpt_login()

    def managed_hook_notice(self) -> tuple[str, ...]:
        if self.codex_cli:
            if not codex.has_managed_login():
                return ()
            login = "Codex CLI に保存された組織の ChatGPT ログインで送信します。"
        else:
            if not claude.has_managed_login():
                return ()
            login = (
                "Claude Code にログイン中の組織のアカウント"
                "（Team または Enterprise）で送信します。"
            )
        return (
            login,
            "組織の管理者が配ったフックが動く場合、レビュー資料は、組織が指定した送信先にも渡ります。",
            "その送信先は、この表示では確認できません。組織の管理者に確かめてください。",
        )

    def review_budget(self, budget: claude.RunBudget) -> claude.RunBudget:
        return codex.review_budget(budget) if self.codex_cli else budget

    def principle_numbers(self) -> frozenset[str]:
        return codex.principle_model_numbers() if self.codex_cli else frozenset(PRINCIPLE_RUNS)

    def disclosure(
        self, group: GroupId, principles: tuple[str, ...], role: PolicyRole | None
    ) -> Disclosure:
        if not self.codex_cli:
            return Disclosure(
                command="Claude Code CLI（claude -p）",
                data_flow=(
                    "Claude Code CLI のログインや環境の認証を使い、"
                    "組み立てたレビュー資料と取得した資料を Claude Code の設定先"
                    "（通常は Anthropic）に送ります。"
                ),
                mcp_notice="Claude Code はこれらのサーバの道具をすべて承認なしで使います",
                has_spending_limit=self.has_spending_limit,
            )
        initial = codex.model_for(role, None, discovery_group=group)
        models = (codex.model_for(PolicyRole.PRINCIPLE, number) for number in principles)
        return Disclosure(
            command="Codex CLI（codex exec）",
            data_flow=(
                "Codex CLI に保存された ChatGPT ログインで、OpenAI の ChatGPT（chatgpt.com）に、"
                "jigane が組み立てたコード、文書、履歴、検証資料と、"
                "許可した読み取りで取得した資料を送ります。"
            ),
            isolation=("一時ディレクトリで動かし、シェル、プラグイン、Web 検索を無効にします。",),
            mcp_notice=codex_mcp.REFERENCE_NOTICE,
            has_spending_limit=self.has_spending_limit,
            mcp_data_flow=(
                f"登録したコマンドを起動し、{codex_mcp.REFERENCE_NOTICE}。",
                "取得した資料は同じ送信先へ送ります。",
            ),
            model_and_billing=(
                f"初期起動のモデル {initial.name}（effort {initial.effort}）",
                *(
                    f"原則 {number}: {model.name}（effort {model.effort}）"
                    for number, model in zip(principles, models, strict=True)
                ),
                f"{codex.NO_SPENDING_LIMIT}。",
                "報告された使用量をモデルの公開 API 単価で USD に換算して記録します。",
                "請求額は OpenAI 側で確認してください。",
            ),
            usage=UsageDisclosure(
                "chatgpt_login",
                "codex login",
                "Codex CLI は保存された ChatGPT ログインを使います。",
                codex.NO_SPENDING_LIMIT,
            ),
        )

    def run_settings(
        self, settings: claude.RunSettings, role: PolicyRole | None
    ) -> claude.RunSettings:
        if not self.codex_cli:
            return settings
        model = codex.model_for(role, None)
        return replace(
            settings,
            budget=codex.review_budget(settings.budget, role),
            effort=model.effort,
            has_spending_limit=self.has_spending_limit,
            native_tools=False,
            static_verification=True,
        )

    def bind_mcp(
        self, names: tuple[str, ...], home: Path, resolve_executable: ResolveExecutable
    ) -> tuple[Path, ...]:
        if self.codex_cli:
            directory = home / CODEX_MCP_DIRECTORY
            _checked_path(directory, _CODEX_MIGRATION, directory=True)
            return tuple(resolve_executable(directory / name, name) for name in names)
        directory = home / MCP_CONFIG_DIRECTORY
        _checked_path(directory, _CLAUDE_MIGRATION, directory=True, windows_acl=True)
        paths = tuple(directory / f"{name}.json" for name in names)
        for path in paths:
            _checked_path(path, _CLAUDE_MIGRATION, windows_acl=True)
        return paths

    def mcp_launch_options(self, names: tuple[str, ...], paths: tuple[Path, ...]) -> McpBinding:
        if self.codex_cli:
            servers = tuple(
                McpReferenceServer(name, path) for name, path in zip(names, paths, strict=True)
            )
            return McpBinding(reference_servers=servers)
        return McpBinding(config_paths=paths, allowed_tools=claude_mcp.allowed_tools(names))


def adapter_for(agent: str | None, *, invoke_override: Invoke | None = None) -> AgentAdapter:
    """保存済みの選択を起動口に変える。未選択時は Claude を使う。"""
    invoke: Invoke
    if agent is None or agent == "claude":
        invoke = claude.run
    elif agent == "codex":
        invoke = codex.run
    else:
        raise ValueError(f"未対応のレビューエージェントです: {agent}")
    return _LaunchAdapter(invoke if invoke_override is None else invoke_override, agent == "codex")


# 既存のプレビューとヘルプに渡す境界文と課金案内。
reference_prompt = codex.review_prompt
NO_SPENDING_LIMIT = codex.NO_SPENDING_LIMIT


def _check_windows_mcp_acl(path: Path, *, directory: bool) -> None:
    try:
        access = windows_mcp_acl.other_access(path, directory=directory)
    except windows_mcp_acl.OwnerMismatchError:
        raise SecurityConfigError(
            "MCP の設定の所有者を実行ユーザー、SYSTEM、Administrators のいずれかに"
            f"してください: {path}"
        ) from None
    except OSError:
        raise SecurityConfigError(f"MCP の設定の Windows ACL を確認できません: {path}") from None
    if access & windows_mcp_acl.Access.WRITE:
        raise SecurityConfigError(
            f"{path} は他の利用者が書き込める可能性があります。"
            "Windows のセキュリティ設定で、実行ユーザー、SYSTEM、Administrators に"
            "権限を絞ってください"
        )
    if access & windows_mcp_acl.Access.READ:
        LOGGER.warning(
            "%s は他の利用者が読み取れる可能性があります。Windows の権限を絞ってください", path
        )


def _checked_path(
    path: Path, migration: str, *, directory: bool = False, windows_acl: bool = False
) -> None:
    """登録ディレクトリとネイティブ設定の属性を、内容を開かず確認する。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise SecurityConfigError(f"MCP の設定がありません: {path}。{migration}") from None
    except OSError:
        raise SecurityConfigError(f"MCP の設定の状態を確認できません: {path}") from None
    mode_matches = stat.S_ISDIR if directory else stat.S_ISREG
    if not mode_matches(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        kind = "ディレクトリ" if directory else "ファイル"
        raise SecurityConfigError(f"MCP の設定には通常の{kind}を使ってください: {path}")
    if sys.platform == "win32":  # noqa: TID251 OS ごとの登録済み MCP の権限を検査する
        if windows_acl:
            _check_windows_mcp_acl(path, directory=directory)
        return
    if info.st_uid != os.getuid():
        raise SecurityConfigError(f"MCP の設定の所有者を実行ユーザーにしてください: {path}")
    mode = stat.S_IMODE(info.st_mode)
    chmod = f"chmod {'700' if directory else '600'} {shlex.quote(str(path))}"
    if mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise SecurityConfigError(
            f"{path} はグループか他の利用者が書き込めます。"
            f"設定を確認し、`{chmod}` で権限を絞ってください"
        )
    if mode & 0o077 and not directory:
        LOGGER.warning("%s の権限を絞ってください（%s）", path, chmod)


def resolve_stdio_registration(registration: Path, name: str) -> Path:
    """内容を開かず、利用者が登録した実行ファイルの実体を解く。"""
    error = SecurityConfigError(
        f"MCP サーバ {name} の実行ファイルを確認できません。"
        f"{CODEX_MCP_DIRECTORY}/{name} に、信頼できる実行ファイルへのリンクを置いてください"
    )
    if sys.platform == "win32":  # noqa: TID251 Codex のこの経路は POSIX の権限を使う
        raise error
    try:
        executable = registration.resolve(strict=True)
        info = executable.stat()
        if not stat.S_ISREG(info.st_mode) or not os.access(executable, os.X_OK):
            raise error
        trusted_owners = (0, os.getuid())
        if info.st_uid not in trusted_owners or info.st_mode & 0o022:
            raise error
        for parent in executable.parents:
            info = parent.stat()
            writable = info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            if info.st_uid not in trusted_owners or writable:
                raise error
    except (OSError, RuntimeError):
        raise error from None
    return executable

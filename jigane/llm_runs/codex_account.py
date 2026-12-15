"""Codex App Server の標準入出力で行うアカウント種別の照会。"""

import json
import os
import select
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from jigane.git import process
from jigane.text.json_input import loads_bounded

_ACCOUNT_RESPONSE_LIMIT = 65536


@dataclass
class _AccountProbe:
    """stdio のアカウント照会。応答を短い期限とサイズで区切る。"""

    server: subprocess.Popen[bytes]  # noqa: TID251 stdio の照会に使う子プロセスの型
    deadline: float
    pending: bytearray = field(default_factory=bytearray)

    def send(self, *messages: dict[str, object]) -> None:
        if self.server.stdin is None:
            raise ValueError("Codex account probe has no input")
        for message in messages:
            self.server.stdin.write((json.dumps(message) + "\n").encode())
        self.server.stdin.flush()

    def response(self, request_id: int) -> dict[str, object]:
        if self.server.stdout is None:
            raise ValueError("Codex account probe has no output")
        size = len(self.pending)
        while True:
            line, separator, rest = self.pending.partition(b"\n")
            if separator:
                self.pending = rest
                result = loads_bounded(bytes(line), 16)
                if isinstance(result, dict) and result.get("id") == request_id:
                    return result
                continue
            remaining = self.deadline - time.monotonic()
            if (
                remaining <= 0
                or size >= _ACCOUNT_RESPONSE_LIMIT
                or not select.select([self.server.stdout], [], [], remaining)[0]
            ):
                break
            chunk = os.read(self.server.stdout.fileno(), min(4096, _ACCOUNT_RESPONSE_LIMIT - size))
            if not chunk:
                break
            self.pending.extend(chunk)
            size += len(chunk)
        return {}


def read_account(
    directory: Path, env: dict[str, str], auth_config: tuple[str, ...]
) -> dict[str, object] | None:
    argv = process.resolve_command(
        [
            "codex",
            "app-server",
            "--listen",
            "stdio://",
            "--disable",
            "hooks",
            "--disable",
            "plugins",
            "--disable",
            "apps",
            "--disable",
            "respect_system_proxy",
            "-c",
            "features.system_proxy_fallback=false",
            *auth_config,
            "-c",
            'model_provider="openai"',
            "-c",
            "analytics.enabled=false",
            "-c",
            'otel.exporter="none"',
            "-c",
            'otel.trace_exporter="none"',
            "-c",
            'otel.metrics_exporter="none"',
            "-c",
            f"log_dir={json.dumps(str(directory / 'log'), ensure_ascii=False)}",
            "-c",
            "check_for_update_on_startup=false",
        ],
        env,
    )
    # 固定の stdio アカウント照会だけ。セッションやモデルの開始要求は送らない。
    with subprocess.Popen(  # noqa: S603, TID251 stdio の読み書きに固定した Codex の照会口
        argv,
        cwd=directory,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        try:
            probe = _AccountProbe(child, time.monotonic() + 5)
            probe.send(
                {
                    "method": "initialize",
                    "id": 1,
                    "params": {"clientInfo": {"name": "jigane", "version": "0.1"}},
                }
            )
            if "result" not in probe.response(1):
                return None
            probe.send(
                {"method": "initialized"},
                {"method": "account/read", "id": 2, "params": {"refreshToken": False}},
            )
            result = probe.response(2).get("result")
            account = result.get("account") if isinstance(result, dict) else None
            return account if isinstance(account, dict) else None
        finally:
            child.kill()

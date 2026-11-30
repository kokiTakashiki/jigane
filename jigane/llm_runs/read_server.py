"""Codex の一回の起動に公開する、作業木の読み取り専用 MCP リソース。"""

import json
import re
import sys
from pathlib import Path, PureWindowsPath

from jigane.git.tree_files import read_tree_file
from jigane.llm_runs.claude import protected_read_path
from jigane.llm_runs.invocation import ReadScope, read_path_key
from jigane.text.json_input import loads_bounded

URI_PREFIX = "jigane-tree://workspace/"
_PROTOCOL_VERSION = "2025-06-18"
_PERCENT_ESCAPE = re.compile(rb"%([0-9A-Fa-f]{2})")
_TEMPLATE = {
    "uriTemplate": URI_PREFIX + "{+path}",
    "name": "Workspace file",
    "mimeType": "text/plain",
}


def _resource_text(uri: object, scope: ReadScope, excluded: frozenset[str]) -> str | None:
    if not isinstance(uri, str) or not uri.startswith(URI_PREFIX):
        return None
    encoded = uri.removeprefix(URI_PREFIX)
    if "?" in encoded or "#" in encoded:
        return None
    try:
        raw = _PERCENT_ESCAPE.sub(
            lambda match: bytes.fromhex(match[1].decode("ascii")), encoded.encode("utf-8")
        )
        path = raw.decode("utf-8")
        if (
            "\\" in path
            or "\0" in path
            or PureWindowsPath(path).drive
            or any(part in ("", ".", "..") for part in path.split("/"))
            or protected_read_path(path)
            or read_path_key(path) in excluded
        ):
            return None
        data = read_tree_file(scope.root, path)
        return None if data is None else data.decode("utf-8")
    except (OSError, UnicodeError):
        return None


def _response(
    request: dict[str, object], scope: ReadScope, excluded: frozenset[str]
) -> dict[str, object]:
    match request.get("method"):
        case "initialize":
            result: dict[str, object] = {
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {"resources": {}},
                "serverInfo": {"name": "jigane-read", "version": "1"},
            }
        case "ping":
            result = {}
        case "tools/list":
            # Codex はリソース専用サーバーの起動時にも道具の一覧を確認する。
            result = {"tools": []}
        case "resources/list":
            result = {"resources": []}
        case "resources/templates/list":
            result = {"resourceTemplates": [_TEMPLATE]}
        case "resources/read":
            params = request.get("params")
            uri = params.get("uri") if isinstance(params, dict) else None
            body = _resource_text(uri, scope, excluded)
            if body is None:
                return {"error": {"code": -32002, "message": "Workspace file is unavailable"}}
            result = {"contents": [{"uri": uri, "mimeType": "text/plain", "text": body}]}
        case _:
            return {"error": {"code": -32601, "message": "Method not found"}}
    return {"result": result}


def serve(scope: ReadScope) -> None:
    excluded = frozenset(map(read_path_key, scope.excluded_paths))
    for line in sys.stdin.buffer:
        try:
            request = loads_bounded(line, 16)
        except ValueError:
            continue
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or "id" not in request:
            continue
        response = {"jsonrpc": "2.0", "id": request["id"], **_response(request, scope, excluded)}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


def main() -> None:
    try:
        root, exclusions = sys.argv[1:]
    except ValueError:
        raise SystemExit("Usage: python -m jigane.llm_runs.read_server ROOT EXCLUSIONS") from None
    error_message = "Cannot load the workspace read exclusions"
    try:
        paths = loads_bounded(Path(exclusions).read_text(encoding="utf-8"), 2)
    except (OSError, ValueError):
        raise SystemExit(error_message) from None
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise SystemExit(error_message)
    serve(ReadScope(Path(root), frozenset(paths)))


if __name__ == "__main__":
    main()

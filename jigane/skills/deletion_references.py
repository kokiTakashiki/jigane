"""削除した宣言への静的な参照候補を、保存した二つの木から集める。"""

from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from difflib import SequenceMatcher
from enum import StrEnum
from pathlib import Path
from typing import Literal

from tree_sitter import Node

from jigane.git.tree_files import read_tree_file, walk_tree_files
from jigane.judgment_map.allow_annotation import split_rows
from jigane.judgment_map.configuration import Config, is_excluded
from jigane.languages import registry
from jigane.languages.base import (
    CallSite,
    ImportedModuleExtractor,
    MemberDecl,
    SequenceAdapter,
    Span,
    TypeDecl,
    TypeScope,
    import_nodes,
    parse,
    span_of,
)
from jigane.languages.grammars import GrammarError
from jigane.llm_runs.claude import protected_read_path
from jigane.markdown.fence import fence, one_line
from jigane.skills.policy_cochange import import_name_prefixes


class Side(StrEnum):
    OLD = "旧側"
    NEW = "新側"


@dataclass(frozen=True)
class Excerpt:
    side: Side
    path: str
    start: int
    lines: tuple[str, ...]

    @property
    def end(self) -> int:
        return self.start + len(self.lines) - 1

    def render(self) -> str:
        label = f"{self.side} {one_line(self.path)}"
        if not self.lines:
            return f"{label}（空のファイル）"
        numbered = "\n".join(f"{n}: {line}" for n, line in enumerate(self.lines, self.start))
        return f"{label}（{self.start}–{self.end} 行）\n{fence(numbered)}"


class Comparison(StrEnum):
    REMAINS = "新側にも参照候補あり"
    MOVED = "新側に同じシグネチャの宣言候補あり"
    NOT_FOUND = "新側で対応する参照候補は見つからず"
    SOURCE_DELETED = "参照元も削除"
    UNAVAILABLE = "新側との比較不可"


@dataclass(frozen=True)
class Reference:
    old: Excerpt
    new: Excerpt | None
    comparison: Comparison


@dataclass(frozen=True)
class _Mention:
    name: str
    span: Span
    kind: Literal["import", "call", "type"]


@dataclass(frozen=True)
class _Source:
    adapter: str
    lines: tuple[str, ...]
    mentions: tuple[_Mention, ...]


def source_allowed(path: str, config: Config) -> bool:
    return not protected_read_path(path) and not is_excluded(path, config)


def _read_source(root: Path, path: str) -> tuple[SequenceAdapter, bytes, str] | None:
    adapter = registry.adapter_for(path)
    if not isinstance(adapter, SequenceAdapter):
        return None
    data = read_tree_file(root, path)
    if data is None or b"\0" in data:
        return None
    try:
        return adapter, data, data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _parsed_source(root: Path, path: str) -> tuple[SequenceAdapter, bytes, str, Node] | None:
    source = _read_source(root, path)
    if source is None:
        return None
    adapter, data, text = source
    try:
        node = parse(adapter, data).root_node
    except GrammarError:
        return None
    return None if node.has_error else (adapter, data, text, node)


def targets_of(
    root: Path, path: str, removed: set[str]
) -> tuple[str, str | None, tuple[str, ...]] | None:
    """旧ファイルのモジュールと、外から参照できる宣言名をアダプターから取る。"""
    source = _parsed_source(root, path)
    if source is None:
        return None
    adapter, data, _, node = source
    types = [item for item in adapter.type_members(node, data, path) if isinstance(item, TypeDecl)]
    module = next((item.qualified_name for item in types if item.kind == "module"), None)
    if removed:
        names = tuple(sorted(f"{module}.{name}" if module else name for name in removed))
    else:
        names = tuple(
            item.qualified_name
            for item in types
            if item.kind != "module" and item.scope is TypeScope.MODULE
        )
    return adapter.name, module, names


def _origin(name: str, imports: Mapping[str, str], module: str | None) -> str:
    head, dot, tail = name.partition(".")
    if head in imports:
        return imports[head] + dot + tail
    return f"{module}.{name}" if module else name


def _type_name(adapter: SequenceAdapter, raw: str) -> str | None:
    name = adapter.simple_type_name(raw)
    # 修飾済みの名前はそのまま扱い、名前空間を捨てて別の型に合わせない。
    qualified = raw.strip().removesuffix("?").split("<", 1)[0].split("[", 1)[0]
    if all(part.isidentifier() for part in qualified.split(".")):
        return qualified
    return name if name.isidentifier() else None


def _type_mentions(
    adapter: SequenceAdapter,
    declarations: list[TypeDecl | MemberDecl],
    imports: Mapping[str, str],
    module: str | None,
) -> Iterator[_Mention]:
    for decl in declarations:
        annotations: tuple[str | None, ...]
        if isinstance(decl, TypeDecl):
            annotations = decl.bases
        else:
            annotations = (
                decl.type_annotation,
                *(param.type_annotation for param in decl.parameters),
            )
        node = decl.node
        data = node.text or b""
        for raw in annotations:
            if not raw or (name := _type_name(adapter, raw)) is None:
                continue
            offset = data.find(raw.encode("utf-8"))
            line = node.start_point.row + 1 + data[: max(offset, 0)].count(b"\n")
            end = line + raw.count("\n") if offset >= 0 else line
            yield _Mention(_origin(name, imports, module), Span(line, end), "type")


def _call_mentions(
    adapter: SequenceAdapter,
    data: bytes,
    root: Node,
    imports: Mapping[str, str],
    module: str | None,
) -> Iterator[_Mention]:
    for site in adapter.call_sites(root, data):
        for call in (site,) if isinstance(site, CallSite) else site.calls:
            receiver = call.receiver.text if call.receiver is not None else None
            spelling = call.name if receiver is None else f"{receiver.decode('utf-8')}.{call.name}"
            kind: Literal["type", "call"] = "call"
            if call.is_creation:
                spelling = _type_name(adapter, call.name) or ""
                kind = "type"
            if spelling and all(part.isidentifier() for part in spelling.split(".")):
                yield _Mention(
                    _origin(spelling, imports, module), Span(call.line, call.line), kind
                )


def _scan(root: Path, path: str) -> _Source | None:
    source = _parsed_source(root, path)
    if source is None:
        return None
    adapter, data, text, node = source
    imports = adapter.imported_name_origins(node, data, path)
    declarations = adapter.type_members(node, data, path)
    module = next(
        (
            item.qualified_name
            for item in declarations
            if isinstance(item, TypeDecl) and item.kind == "module"
        ),
        None,
    )
    mentions: list[_Mention] = []
    for item in import_nodes(adapter, node):
        names = set(adapter.imported_name_origins(item, data, path).values())
        if isinstance(adapter, ImportedModuleExtractor):
            names.update(
                entry.module
                for entry in adapter.imported_modules(item, data)
                if not entry.module.startswith(".")
            )
        span = span_of(item)
        mentions.extend(_Mention(name, span, "import") for name in sorted(names))
    mentions.extend(_type_mentions(adapter, declarations, imports, module))
    mentions.extend(_call_mentions(adapter, data, node, imports, module))
    rows = split_rows(text.removesuffix("\n")) if text else []
    return _Source(adapter.name, tuple(row.removesuffix("\r") for row in rows), tuple(mentions))


def _changed_range(diff: SequenceMatcher[str], span: Span, new_count: int) -> Span | None:
    """参照に重なる変更の新側。純削除では、その前後で残った行を示す。"""
    for kind, first, last, start, end in diff.get_opcodes():
        if kind == "equal" or last < span.start_line or first >= span.end_line:
            continue
        if start < end:
            return Span(start + 1, end)
        if new_count:
            return Span(max(1, start), min(new_count, start + 1))
    return None


def _excerpt(source: _Source, side: Side, path: str, span: Span, limit: int) -> Excerpt:
    start = span.start_line
    end = min(span.end_line, start + limit - 1)
    return Excerpt(side, path, start, source.lines[start - 1 : end])


def _compare(
    old: _Source,
    new: _Source | None,
    old_path: str,
    new_path: str | None,
    mentions: list[_Mention],
    max_lines: int,
    diff: SequenceMatcher[str] | None,
) -> Iterator[Reference]:
    remaining: dict[tuple[str, str], list[Span]] = defaultdict(list)
    if new is not None and new.adapter == old.adapter:
        for mention in reversed(new.mentions):
            remaining[(mention.kind, mention.name)].append(mention.span)
    else:
        new = None
    for mention in sorted(
        mentions, key=lambda hit: (hit.span.start_line, -len(hit.name), hit.name)
    ):
        matches = remaining[(mention.kind, mention.name)]
        span: Span | None
        if matches:
            comparison, span = Comparison.REMAINS, matches.pop()
        elif diff is not None and new is not None:
            comparison = Comparison.NOT_FOUND
            span = _changed_range(diff, mention.span, len(new.lines))
        else:
            comparison = Comparison.SOURCE_DELETED if new_path is None else Comparison.UNAVAILABLE
            span = None
        old_limit = (max_lines + 1) // 2 if span is not None else max_lines
        before = _excerpt(old, Side.OLD, old_path, mention.span, old_limit)
        after = None
        if new is not None and new_path is not None and span is not None and max_lines > old_limit:
            after = _excerpt(new, Side.NEW, new_path, span, max_lines - old_limit)
        yield Reference(before, after, comparison)


def find_references(
    base_tree: Path,
    head_tree: Path,
    config: Config,
    destinations: Mapping[str, str | None],
    modules: Mapping[tuple[str, str], set[str]],
    declarations: Mapping[tuple[str, str], set[str]],
    max_lines: int,
) -> dict[str, list[Reference]]:
    """旧木を一巡し、参照があるファイルだけ新側と照合する。"""
    found: dict[str, list[Reference]] = defaultdict(list)
    if not modules and not declarations:
        return found
    for path in walk_tree_files(base_tree, base_tree):
        new_path = destinations.get(path, path)
        if not source_allowed(path, config) or (
            new_path is not None and not source_allowed(new_path, config)
        ):
            continue
        old = _scan(base_tree, path)
        if old is None:
            continue
        hits: dict[str, list[_Mention]] = defaultdict(list)
        for mention in old.mentions:
            owners = set(declarations.get((old.adapter, mention.name), ()))
            for name in import_name_prefixes(mention.name):
                owners.update(modules.get((old.adapter, name), ()))
            for owner in owners - ({path} if new_path is None else set()):
                hits[owner].append(mention)
        if hits:
            new = None if new_path is None else _scan(head_tree, new_path)
            diff = (
                SequenceMatcher(None, old.lines, new.lines)
                if new is not None and new.adapter == old.adapter
                else None
            )
            for owner, mentions in hits.items():
                found[owner].extend(_compare(old, new, path, new_path, mentions, max_lines, diff))
    return found

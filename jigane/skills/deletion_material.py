"""micro の差分単位に載せる削除の旧本文と参照元。分割の前に組み立てる。"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from jigane.git.tree_files import TreeFileState, read_tree_file, tree_file_state
from jigane.judgment_map.classification import ChangeKind, FilePair, Segment, is_whole_deletion
from jigane.judgment_map.configuration import Config
from jigane.judgment_map.micro_selection import MicroDiffSelection
from jigane.languages import registry
from jigane.languages.base import parse
from jigane.languages.grammars import GrammarError
from jigane.policy_materials.moved_declarations import PlacedDeclaration, find_moved
from jigane.skills.deletion_references import (
    Comparison,
    Excerpt,
    Reference,
    Side,
    find_references,
    source_allowed,
    targets_of,
)


@dataclass(frozen=True)
class ExcerptLimits:
    lines: int
    locations: int
    characters: int


EXCERPT_LIMITS = ExcerptLimits(lines=40, locations=3, characters=6000)


@dataclass(frozen=True)
class DeletionMaterial:
    path: str
    deleted: Excerpt | None
    references: tuple[Excerpt, ...]
    omitted_references: int
    text: str


type _ExcerptLocation = tuple[Side, str, int, int]


def _assemble(
    path: str, deleted: Excerpt | None, candidates: Sequence[Reference], limits: ExcerptLimits
) -> DeletionMaterial:
    shown: set[_ExcerptLocation] = set()
    skipped: set[frozenset[_ExcerptLocation]] = set()
    positions: list[str] = []
    excerpts: list[Excerpt] = []
    used = 0
    for item in sorted(
        candidates,
        key=lambda ref: (
            ref.comparison is not Comparison.REMAINS,
            (ref.new or ref.old).path,
            (ref.new or ref.old).start,
            ref.old.path,
            ref.old.start,
        ),
    ):
        unique = {
            (part.side, part.path, part.start, part.end): part
            for part in (item.old, item.new)
            if part is not None and part.lines
        }
        parts = {key: part for key, part in unique.items() if key not in shown}
        if not parts:
            continue
        if len(positions) >= limits.locations:
            skipped.add(frozenset(unique))
            continue
        rendered = "\n".join((item.comparison, *(part.render() for part in parts.values())))
        cost = len(rendered) + 2 * bool(positions)
        if used + cost > limits.characters:
            skipped.add(frozenset(unique))
            continue
        # 上限で省いた抜粋は、後続の候補が上限に収まれば使える。
        shown.update(parts)
        positions.append(rendered)
        excerpts.extend(parts.values())
        used += cost
    omitted = sum(not shown.issuperset(candidate) for candidate in skipped)
    refs = []
    if deleted is not None:
        refs.append(f"### 削除したファイル\n{deleted.render()}")
    refs.append(
        "### 静的に照合した参照元の候補\n"
        "アダプターが位置を返せる import・型・呼び出しを照合しました。"
        "動的な呼び出し、文字列、解析対象外の言語や構文はこの資料で確認できません。"
    )
    refs.extend(positions or ["収録できる参照候補はありませんでした。"])
    if omitted:
        refs.append(f"上限のため参照候補 {omitted} 位置を省略しました。")
    return DeletionMaterial(path, deleted, tuple(excerpts), omitted, "\n\n".join(refs) + "\n")


def _destinations(
    pairs: Sequence[FilePair], head_tree: Path, config: Config
) -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for pair in pairs:
        old, new = pair.old_path, pair.new_path
        if old is None:
            continue
        if (
            new not in (None, old)
            and new is not None
            and source_allowed(old, config)
            and source_allowed(new, config)
            and tree_file_state(head_tree, old) is not TreeFileState.MISSING
        ):
            # 複写で旧名が残るときは、その同名の参照元を調べる。
            result.setdefault(old, old)
        else:
            result[old] = new
    return result


def _removed_declarations(segments: Sequence[Segment]) -> dict[tuple[str, str | None], set[str]]:
    result: dict[tuple[str, str | None], set[str]] = defaultdict(set)
    for segment in segments:
        if (
            segment.change_kind is ChangeKind.REMOVED
            and segment.old_path is not None
            and segment.old_span is not None
            and segment.qualified_name
        ):
            result[(segment.old_path, segment.new_path)].add(segment.qualified_name)
    return result


def _placed(
    root: Path, path: str, side: Side, names: set[str] | None
) -> list[PlacedDeclaration[Excerpt]]:
    adapter = registry.adapter_for(path)
    data = read_tree_file(root, path) if adapter is not None else None
    if adapter is None or data is None or b"\0" in data:
        return []
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return []
    try:
        node = parse(adapter, data).root_node
    except GrammarError:
        return []
    if node.has_error:
        return []
    result = []
    for declaration in adapter.declarations(node, data):
        name = declaration.qualified_name
        if (
            not declaration.is_public
            or declaration.kind == "variable"
            or (names is not None and name not in names)
        ):
            continue
        span = declaration.signature
        signature = tuple(lines[span.start_line - 1 : span.end_line])
        result.append(
            PlacedDeclaration(
                name,
                f"{adapter.name}:{declaration.kind}",
                path,
                "\n".join(signature),
                Excerpt(side, path, span.start_line, signature),
            )
        )
    return result


def _moves(
    base: Path,
    head: Path,
    pairs: Sequence[FilePair],
    segments: Sequence[Segment],
    config: Config,
    deleted_paths: Sequence[str],
    max_lines: int,
) -> dict[str, list[Reference]]:
    old = [item for path in deleted_paths for item in _placed(base, path, Side.OLD, None)]
    added: dict[tuple[str | None, str], set[str]] = defaultdict(set)
    for segment in segments:
        if segment.change_kind is ChangeKind.ADDED and segment.new_path is not None:
            added[(segment.old_path, segment.new_path)].add(segment.qualified_name)
    new = []
    if old:
        for pair in pairs:
            before, after = pair.old_path, pair.new_path
            if (
                after is None
                or not source_allowed(after, config)
                or (before is not None and not source_allowed(before, config))
            ):
                continue
            names = None if before is None else added.get((before, after), set())
            if names is None or names:
                new.extend(_placed(head, after, Side.NEW, names))
    result: dict[str, list[Reference]] = defaultdict(list)
    for move in find_moved(old, new):
        old_excerpt, new_excerpt = move.old.item, move.new.item
        old_excerpt = replace(old_excerpt, lines=old_excerpt.lines[: (max_lines + 1) // 2])
        new_excerpt = replace(
            new_excerpt, lines=new_excerpt.lines[: max_lines - len(old_excerpt.lines)]
        )
        result[old_excerpt.path].append(Reference(old_excerpt, new_excerpt, Comparison.MOVED))
    return result


def build_deletion_materials(
    selection: MicroDiffSelection, limits: ExcerptLimits
) -> dict[str, DeletionMaterial]:
    """選定した差分に、削除の旧本文と参照元を組み立てる。"""
    base_tree = selection.base_tree
    head_tree = selection.head_tree
    config = selection.config
    deleted: dict[str, Excerpt | None] = {}
    modules: dict[tuple[str, str], set[str]] = defaultdict(set)
    declarations: dict[tuple[str, str], set[str]] = defaultdict(set)
    removed = _removed_declarations(selection.segments)
    for diff in selection.diffs:
        if diff.pair.old_path is None:
            continue
        old_path, new_path = diff.pair.old_path, diff.pair.new_path
        whole = is_whole_deletion(diff.pair)
        names = removed.get((old_path, new_path), set())
        if not whole and not names:
            continue
        path = diff.path
        targets = targets_of(base_tree, old_path, names if not whole else set())
        # 新側が無い統一差分は、ハンクの見出し一行と旧本文の全行を持つ。
        body = (
            Excerpt(Side.OLD, path, 1, tuple(line[1:] for line in diff.lines[3:]))
            if whole
            else None
        )
        deleted.setdefault(path, body)
        if targets is None:
            continue
        adapter, module, declarations_found = targets
        if module is not None and whole:
            modules[(adapter, module)].add(path)
        for declaration in declarations_found:
            declarations[(adapter, declaration)].add(path)
    references = find_references(
        base_tree,
        head_tree,
        config,
        _destinations(selection.pairs, head_tree, config),
        modules,
        declarations,
        limits.lines,
    )
    for path, moves in _moves(
        base_tree,
        head_tree,
        [diff.pair for diff in selection.diffs],
        selection.segments,
        config,
        [path for path, body in deleted.items() if body is not None],
        limits.lines,
    ).items():
        references.setdefault(path, []).extend(moves)
    return {
        path: _assemble(path, body, references.get(path, ()), limits)
        for path, body in deleted.items()
    }

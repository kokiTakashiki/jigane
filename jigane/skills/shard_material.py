"""通常の差分に提示した新側の根拠行を索引にする。"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from jigane.git.tree_files import TreeFileState, tree_file_state
from jigane.markdown.fence import one_line
from jigane.preconditions.integers import positive_int
from jigane.skills import shards
from jigane.skills.deletion_material import EXCERPT_LIMITS
from jigane.skills.deletion_references import Excerpt, Side

_HUNK = re.compile(r"@@ -\d+(?:,(?P<old_count>\d+))? \+(?P<start>\d+)(?:,(?P<new_count>\d+))? @@")

type EvidenceLines = dict[str, dict[int, str]]


def line_range(location: object) -> tuple[int, int, str] | None:
    if not isinstance(location, dict):
        return None
    start = positive_int(location.get("start_line"))
    end = positive_int(location.get("end_line"))
    path = location.get("path")
    if start is None or end is None or end < start or not isinstance(path, str):
        return None
    return start, end, path


def covers(lines: dict[int, str], start: int, end: int) -> bool:
    return end - start < len(lines) and all(n in lines for n in range(start, end + 1))


@dataclass(frozen=True)
class DeletionEvidence:
    """発見役の担当と、補助資料を含めて提示した根拠行。"""

    owned: EvidenceLines
    lines: EvidenceLines
    old_paths: frozenset[str]
    deletions: dict[str, Side]

    def applies(self, locations: Sequence[object]) -> bool:
        return any(
            path in self.deletions
            for item in locations
            if isinstance(item, dict) and isinstance((path := item.get("path")), str)
        )

    def owns(self, locations: Sequence[object]) -> bool:
        anchors = [position for item in locations if (position := line_range(item)) is not None]
        # 削除を挙げた候補は担当する削除の行を要る。丸ごとの削除を挙げたときは旧行を優先する。
        deleted = [position for position in anchors if position[2] in self.deletions]
        whole = [position for position in deleted if self.deletions[position[2]] is Side.OLD]
        return any(
            covers(self.owned.get(path, {}), start, end)
            for start, end, path in whole or deleted or anchors
        )

    def excerpts(self, locations: Sequence[object]) -> tuple[Excerpt, ...]:
        """位置が揃っていれば、上限内に収まる範囲を返す。"""
        if not self.owns(locations):
            return ()
        result: list[Excerpt] = []
        used = 0
        limits = EXCERPT_LIMITS
        seen: set[tuple[int, int, str]] = set()
        for item in locations:
            position = line_range(item)
            if position is None:
                return ()
            if position in seen:
                continue
            seen.add(position)
            start, end, path = position
            lines = self.lines.get(path, {})
            if not covers(lines, start, end) or end - start >= limits.lines:
                return ()
            side = Side.OLD if path in self.old_paths else Side.NEW
            excerpt = Excerpt(side, path, start, tuple(lines[n] for n in range(start, end + 1)))
            used += len(excerpt.render()) + 2 * bool(result)
            if len(result) >= limits.locations or used > limits.characters:
                return ()
            result.append(excerpt)
        return tuple(result)


def excerpt_lines(excerpts: Sequence[Excerpt]) -> EvidenceLines:
    result: EvidenceLines = {}
    for part in excerpts:
        result.setdefault(part.path, {}).update(enumerate(part.lines, part.start))
    return result


def deletion_paths(units: Sequence[shards.Unit], head_tree: Path) -> dict[str, Side]:
    return {
        unit.path: (
            Side.OLD
            if unit.deletion_side is Side.OLD
            and tree_file_state(head_tree, unit.path) is TreeFileState.MISSING
            else Side.NEW
        )
        for unit in units
        if unit.deletion_side is not None
    }


def deletion_evidence(
    units: Sequence[shards.Unit],
    head_tree: Path,
    deletions: dict[str, Side] | None = None,
) -> DeletionEvidence:
    """提示した新側、または新木に存在しないパスの旧側を、担当ごとに引ける形にする。"""
    owned: EvidenceLines = {}
    lines: EvidenceLines = {}
    old_paths = frozenset(
        part.path
        for unit in units
        for part in unit.deletion_excerpts
        if part.side is Side.OLD and tree_file_state(head_tree, part.path) is TreeFileState.MISSING
    )
    for unit in units:
        primary = _new_lines(unit)
        for part in unit.deletion_excerpts:
            if (part.side is Side.OLD) != (part.path in old_paths):
                continue
            rows = dict(enumerate(part.lines, part.start))
            lines.setdefault(part.path, {}).update(rows)
            if part.side is Side.OLD and part.path == unit.path and unit.deletion_side is Side.OLD:
                primary.update(rows)
        owned.setdefault(unit.path, {}).update(primary)
        lines.setdefault(unit.path, {}).update(primary)
    return DeletionEvidence(
        owned,
        lines,
        old_paths,
        deletion_paths(units, head_tree) if deletions is None else deletions,
    )


def presented_lines(units: Sequence[shards.Unit], changes: str) -> EvidenceLines:
    """発見時の差分と検証に送る保存差分が一致するファイルの行だけを返す。"""
    result: EvidenceLines = {}
    # 変更の節の最初の柵にある差分だけを照合する。後続の設定冒頭は含めない。
    opening, _, rest = changes.partition("\n```")
    diff = ""
    if rest:
        extra_ticks, _, fenced = rest.partition("\n")
        if not opening.endswith("\n") or extra_ticks.strip("`"):
            return result
        diff = "\n" + fenced.partition("\n```" + extra_ticks)[0]
    for unit in units:
        section = "\n".join(unit.diff_lines)
        if f"\n{section}\n" in diff:
            result[unit.path] = _new_lines(unit)
    return result


def _new_lines(unit: shards.Unit) -> dict[int, str]:
    result: dict[int, str] = {}
    lines = unit.diff_lines[2:]
    cursor = 0
    while cursor < len(lines):
        header = lines[cursor]
        match = _HUNK.fullmatch(header)
        if match is None:
            raise ValueError(f"{one_line(unit.path)}: ハンクの見出しを確認できません")
        position = int(match["start"])
        old, new = int(match["old_count"] or 1), int(match["new_count"] or 1)
        cursor += 1
        while cursor < len(lines) and (old or new):
            line = lines[cursor]
            if not line or line[0] not in " +-":
                break
            old -= line[0] != "+"
            if line[0] != "-":
                new -= 1
                result[position] = line[1:]
                position += 1
            cursor += 1
        if old or new:
            raise ValueError(f"{one_line(unit.path)} {header}: 旧新行の数が一致しません")
    return result

"""差分レビューの micro が費用上限の適用前に担当するファイルを選ぶ。"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from jigane.gates.explanation import GateExplanation
from jigane.git.protected_paths import protected_read_path
from jigane.judgment_map.changes import (
    OMITTED_BINARY,
    OMITTED_GENERATED,
    OMITTED_TOO_LARGE,
    file_change,
)
from jigane.judgment_map.classification import FilePair, Segment
from jigane.judgment_map.configuration import Config, is_excluded, load_config
from jigane.judgment_map.kinds import Kind
from jigane.markdown.fence import one_line
from jigane.preconditions.required import required
from jigane.storage.review_error import ReviewError

MICRO_DELETION_EXPLANATION = GateExplanation(
    "振る舞いの削除があります。",
    "実装レビュー（micro）の対象を選べなかったため、削除の影響は確認されません。",
    "削除した振る舞いを使う箇所や、代わりの経路を確認してください。",
)


@dataclass(frozen=True)
class SelectedDiff:
    pair: FilePair
    path: str
    lines: tuple[str, ...]


@dataclass(frozen=True)
class MicroDiffSelection:
    base_tree: Path
    head_tree: Path
    config: Config
    pairs: Sequence[FilePair]
    segments: Sequence[Segment]
    diffs: tuple[SelectedDiff, ...]
    withheld: tuple[str, ...]
    omissions: tuple[str, ...]
    removal_without_targets: Segment | None


def diff_trees_available(base_tree: Path, head_tree: Path) -> bool:
    return all(not root.is_symlink() and root.is_dir() for root in (base_tree, head_tree))


def select_micro_diff(
    base_tree: Path | None, head_tree: Path, pairs: Sequence[FilePair], segments: Sequence[Segment]
) -> MicroDiffSelection:
    """保存前または保存済みの木とファイル対から、警告と計画が共用する差分を選ぶ。"""
    if base_tree is None or not diff_trees_available(base_tree, head_tree):
        raise ReviewError("変更前と変更後の木を確認できません。refresh で作り直してください。")
    # 変更を出す側が除外を緩められないよう、設定は旧木から読む。
    config = load_config(base_tree)
    diffs: list[SelectedDiff] = []
    withheld: list[str] = []
    omissions: list[str] = []
    for pair in pairs:
        path = required(pair.new_path or pair.old_path)
        names = tuple(name for name in (pair.old_path, pair.new_path) if name is not None)
        secret = next((name for name in names if protected_read_path(name)), None)
        if secret is not None:
            withheld.append(secret)
            continue
        if any(is_excluded(name, config) for name in names):
            omissions.append(f"{one_line(path)}: {OMITTED_GENERATED}")
            continue
        lines = file_change(base_tree, head_tree, pair, config)
        reason = lines[-1]
        if reason in (OMITTED_GENERATED, OMITTED_BINARY, OMITTED_TOO_LARGE):
            omissions.append(f"{one_line(path)}: {reason}")
            continue
        diffs.append(SelectedDiff(pair, path, tuple(lines)))
    removal = None if diffs else _first_behavior_removal(segments)
    return MicroDiffSelection(
        base_tree,
        head_tree,
        config,
        pairs,
        segments,
        tuple(diffs),
        tuple(dict.fromkeys(withheld)),
        tuple(dict.fromkeys(omissions)),
        removal,
    )


def _first_behavior_removal(segments: Sequence[Segment]) -> Segment | None:
    return min(
        (
            item
            for item in segments
            if item.kind is Kind.BEHAVIOR_REMOVAL and item.old_path is not None
        ),
        key=lambda item: (
            required(item.old_path),
            item.old_span.start_line if item.old_span is not None else 0,
        ),
        default=None,
    )

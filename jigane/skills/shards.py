"""実装のスキルのシャード。単位（差分またはファイル）を、大きさが揃うよう分ける。

シャードは計画ごとの型の和にする。計画の種類は ShardPlan だけが持つ。
"""

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import assert_never

from jigane.design.review_documents import read_attachments, read_document, version_drifts
from jigane.git.tree_files import MAX_REVIEW_FILE_BYTES, TreeFileTooLargeError, read_tree_bytes
from jigane.groups.definitions import GroupId
from jigane.judgment_map.changes import (
    OMITTED_BINARY,
    OMITTED_GENERATED,
    OMITTED_TOO_LARGE,
    file_change,
)
from jigane.judgment_map.classification import FilePair, Segment, is_whole_deletion
from jigane.judgment_map.configuration import is_excluded, load_config
from jigane.judgment_map.micro_selection import MicroDiffSelection, select_micro_diff
from jigane.llm_runs import claude
from jigane.markdown.fence import fence, one_line
from jigane.policy_materials.design_doc import shard_materials
from jigane.preconditions.required import required
from jigane.reviews.attachments import AttachmentContent, VersionDrift
from jigane.reviews.lifecycle import (
    DesignDocOrigin,
    FeatureOrigin,
    PullRequestOrigin,
    RangeOrigin,
    Review,
    ReviewOrigin,
)
from jigane.reviews.stored_pairs import load_pairs
from jigane.skills.deletion_material import EXCERPT_LIMITS, build_deletion_materials
from jigane.skills.deletion_references import Excerpt, Side

SHARD_BYTES = 30_000
# 既定のシャード数の上限。小さな差分はこの数までで収まる
MAX_SHARDS = 4
# 4 シャードのプロンプトが 1 回の起動の上限で止まるときだけ、ここまで増やす（sharded.plan_shards）
MAX_GROWN_SHARDS = 8
LOGGER = logging.getLogger(__name__)
_OMITTED_MARKERS = (OMITTED_GENERATED, OMITTED_BINARY, OMITTED_TOO_LARGE)


class ShardPlanKind(StrEnum):
    """シャードの計画の種類。差分の周り、選んだファイルの全文、設計書とファイル。"""

    DIFF = "diff"
    FILES = "files"
    DESIGN = "design"


def plan_kind_of(origin: ReviewOrigin) -> ShardPlanKind:
    """レビューの出所から計画の種類を決める、唯一の置き場。"""
    match origin:
        case PullRequestOrigin() | RangeOrigin():
            return ShardPlanKind.DIFF
        case FeatureOrigin():
            return ShardPlanKind.FILES
        case DesignDocOrigin():
            return ShardPlanKind.DESIGN
        case _:
            assert_never(origin)


def plan_kind_for(group: GroupId, review: Review) -> ShardPlanKind:
    """群が使う計画の種類。実装とセキュリティは、出所の種類をそのまま使う。"""
    kind = plan_kind_of(review.origin)
    match group:
        case GroupId.MICRO | GroupId.SECURITY:
            return kind
        case GroupId.MACRO:
            raise ValueError("方針の群はシャードに分けません")
        case _:
            assert_never(group)


@dataclass(frozen=True)
class Unit:
    path: str
    text: str
    size: int
    diff_lines: tuple[str, ...] = ()
    deletion_excerpts: tuple[Excerpt, ...] = ()
    deletion_side: Side | None = None


@dataclass(frozen=True)
class _UnitShard:
    """単位（差分またはファイルの本文）の束を受け持つシャードの共通部。"""

    units: tuple[Unit, ...]

    @property
    def paths(self) -> list[str]:
        return sorted({unit.path for unit in self.units})

    @property
    def size(self) -> int:
        return sum(unit.size for unit in self.units)


@dataclass(frozen=True)
class DiffShard(_UnitShard):
    """差分の周りを受け持つシャード。"""

    note: str = ""
    contracts: str = ""


@dataclass(frozen=True)
class FullTextShard(_UnitShard):
    """選んだファイルの全文を受け持つシャード。units はファイルごとの本文。"""


@dataclass(frozen=True)
class DesignFileShard(_UnitShard):
    """設計書の計画で、選んだコードのファイルを受け持つシャード。"""

    document_path: str
    # 設計書の全文（行番号付き）
    document: str
    # 受け持つファイルごとの、設計書が名指した節と候補にした理由
    selection: str
    # 付属の文書。パスは指摘の根拠に認める位置になる
    attachments: tuple[AttachmentContent, ...] = ()

    @property
    def size(self) -> int:
        texts = (self.document, self.selection, *(item.text for item in self.attachments))
        return super().size + sum(len(text.encode("utf-8")) for text in texts)


@dataclass(frozen=True)
class DesignDocumentShard:
    """設計書の計画で、設計書そのものを受け持つシャード。単位は持たない。"""

    document_path: str
    # 設計書の全文（行番号付き）と見出しの木
    document: str
    structure: str
    # ファイルのシャードのどれかが受け持つファイル。受け渡しの懸念の振り分けに使う
    covered: frozenset[str]
    # 付属の文書。パスは指摘の根拠に認める位置になる
    attachments: tuple[AttachmentContent, ...] = ()

    @property
    def units(self) -> tuple[Unit, ...]:
        return ()

    @property
    def paths(self) -> list[str]:
        return [self.document_path]

    @property
    def size(self) -> int:
        texts = (self.document, self.structure, *(item.text for item in self.attachments))
        return sum(len(text.encode("utf-8")) for text in texts)


Shard = DiffShard | FullTextShard | DesignFileShard | DesignDocumentShard


def scope_paths(shard: Shard) -> set[str]:
    """指摘の根拠に認める位置のパス。設計書の計画のファイルのシャードは設計書も認める。"""
    match shard:
        case DesignFileShard():
            return {*shard.paths, shard.document_path, *(item.path for item in shard.attachments)}
        case DesignDocumentShard():
            return {*shard.paths, *(item.path for item in shard.attachments)}
        case DiffShard() | FullTextShard():
            return set(shard.paths)
        case _:
            assert_never(shard)


@dataclass(frozen=True)
class ShardPlan:
    kind: ShardPlanKind
    # 差分の単位、またはファイルの単位。設計書は含まない
    units: tuple[Unit, ...]
    shards: tuple[Shard, ...]
    # 実行を止めないが利用者へ知らせる、保存した版との食い違い。文は drift_notice が組む
    drifts: tuple[VersionDrift, ...] = ()
    # 秘密のファイル名に当たるため、単位に入れず送らなかったパス。利用者へ知らせる
    withheld: tuple[str, ...] = ()
    omissions: tuple[str, ...] = ()
    removal_without_targets: Segment | None = None
    excluded_pairs: frozenset[FilePair] = frozenset()

    @property
    def target_paths(self) -> set[str]:
        return {unit.path for unit in self.units}


def _unit(path: str, text: str) -> Unit:
    return Unit(path, text, len(text.encode("utf-8")))


def diff_unit(path: str, lines: tuple[str, ...]) -> Unit:
    text = fence("\n".join(lines)) + "\n"
    return Unit(path, text, len(text.encode("utf-8")), lines)


def build_units(review: Review) -> list[Unit]:
    """レビューの対象から単位を作る。丸ごと削除したファイルと生成物は入れない。"""
    return build_units_and_withheld(review)[0]


def build_units_and_withheld(
    review: Review, *, omissions: list[str] | None = None
) -> tuple[list[Unit], tuple[str, ...]]:
    """単位と、秘密のファイル名に当たるため単位に入れなかったパス。本文は読まない。"""
    withheld: list[str] = []
    root = Path(review.repository_root)
    base_tree = review.base_tree_path
    if plan_kind_of(review.origin) is ShardPlanKind.DIFF and base_tree is not None:
        return _diff_units(review, root, base_tree, withheld, omissions), tuple(withheld)
    return _file_units(review, root, withheld), tuple(withheld)


def secret_path_for(pair: FilePair) -> str | None:
    """差分は変更の両側を読むため、改名や複写の旧名も検査する。"""
    return next(
        (
            path
            for path in (pair.old_path, pair.new_path)
            if path is not None and claude.is_secret_file(path)
        ),
        None,
    )


def _diff_units(
    review: Review,
    root: Path,
    base_tree: Path,
    withheld: list[str],
    omissions: list[str] | None = None,
) -> list[Unit]:
    # PR の作者が設定を緩められないよう、除外は変更前のツリーから読む
    config = load_config(base_tree)
    units: list[Unit] = []
    for pair in load_pairs(review.id):
        # new_path が None は丸ごとの削除。実装は変更後のコードを読むため入れない。
        if is_whole_deletion(pair):
            continue
        new_path = required(pair.new_path)
        if is_excluded(new_path, config):
            if omissions is not None:
                omissions.append(f"{one_line(new_path)}: {OMITTED_GENERATED}")
            continue
        secret = secret_path_for(pair)
        if secret is not None:
            withheld.append(secret)
            continue
        lines = file_change(base_tree, root, pair, config)
        reason = lines[-1]
        if reason in _OMITTED_MARKERS:
            if omissions is not None:
                omissions.append(f"{one_line(new_path)}: {reason}")
            continue
        units.append(diff_unit(new_path, tuple(lines)))
    return units


def micro_diff_units(selection: MicroDiffSelection) -> list[Unit]:
    """共通選定で決まった差分に削除資料を添え、シャードの単位にする。"""
    material = build_deletion_materials(selection, EXCERPT_LIMITS)
    units = []
    for diff in selection.diffs:
        if is_whole_deletion(diff.pair):
            continue
        unit = diff_unit(diff.path, diff.lines)
        partial = material.get(unit.path)
        if partial is None or partial.deleted is not None:
            units.append(unit)
            continue
        text = f"{unit.text}\n{partial.text}"
        units.append(
            Unit(
                unit.path,
                text,
                len(text.encode("utf-8")),
                unit.diff_lines,
                partial.references,
                Side.NEW,
            )
        )
    units.extend(
        replace(
            _unit(deletion.path, deletion.text),
            deletion_excerpts=(deletion.deleted, *deletion.references),
            deletion_side=Side.OLD,
        )
        for deletion in material.values()
        if deletion.deleted is not None
    )
    return units


def _file_units(review: Review, root: Path, withheld: list[str]) -> list[Unit]:
    config = load_config(root)
    units: list[Unit] = []
    for path in review.paths:
        if is_excluded(path, config):
            continue
        if claude.is_secret_file(path):
            withheld.append(path)
            continue
        try:
            data = read_tree_bytes(root, path, max_bytes=MAX_REVIEW_FILE_BYTES)
        except TreeFileTooLargeError:
            LOGGER.warning(
                "%s は %d バイトを超えるため、レビューの対象から除きました",
                path,
                MAX_REVIEW_FILE_BYTES,
            )
            continue
        if data is None:
            continue
        try:
            body = data.decode("utf-8")
        except UnicodeDecodeError:
            # バイナリは行を読めないため、実装の対象にしない。
            continue
        units.append(_unit(path, f"=== {one_line(path)} ===\n{fence(body)}\n"))
    return units


def shard_count(total_bytes: int, unit_count: int, limit: int = MAX_SHARDS) -> int:
    if unit_count == 0:
        return 0
    wanted = math.ceil(total_bytes / SHARD_BYTES)
    # 単位より多く分けても空のシャードが増えるだけのため、単位の数も上限にする。
    return max(1, min(wanted, limit, unit_count))


def assign_shards[S](
    units: list[Unit], make: Callable[[tuple[Unit, ...]], S], limit: int = MAX_SHARDS
) -> list[S]:
    """最長処理時間優先。大きい順（同じ大きさはパス順）に、最も軽いシャードへ入れる。

    limit は分ける数の上限。既定は MAX_SHARDS で、増やすのは sharded.plan_shards だけ。
    """
    count = shard_count(sum(unit.size for unit in units), len(units), limit)
    buckets: list[list[Unit]] = [[] for _ in range(count)]
    loads = [0] * count
    for unit in sorted(units, key=lambda item: (-item.size, item.path)):
        lightest = loads.index(min(loads))
        buckets[lightest].append(unit)
        loads[lightest] += unit.size
    return [make(tuple(bucket)) for bucket in buckets]


def _design_shards(
    review: Review, origin: DesignDocOrigin, units: list[Unit], limit: int
) -> tuple[list[Shard], tuple[VersionDrift, ...]]:
    root = Path(review.repository_root)
    read = read_document(root, origin.document_path, "設計書")
    materials = shard_materials(
        root,
        origin.document_path,
        read.text,
        origin.selection,
    )
    attached = read_attachments(review)
    drifts = version_drifts(review, read, attached)

    def file_shard(bucket: tuple[Unit, ...]) -> DesignFileShard:
        paths = sorted(unit.path for unit in bucket)
        return DesignFileShard(
            bucket,
            origin.document_path,
            materials.document,
            "\n".join(materials.reasons.get(path, f"- {path}") for path in paths),
            attached,
        )

    file_shards = assign_shards(units, file_shard, limit)
    document_shard = DesignDocumentShard(
        origin.document_path,
        materials.document,
        materials.structure,
        frozenset(path for shard in file_shards for path in shard.paths),
        attached,
    )
    return [document_shard, *file_shards], drifts


def build_plan(
    review: Review,
    group: GroupId,
    limit: int = MAX_SHARDS,
    *,
    track_omissions: bool = False,
    include_deletions: bool = False,
) -> ShardPlan:
    """群と出所から、計画の種類、単位、シャードを組む。種類ごとの分岐はここだけ。"""
    kind = plan_kind_for(group, review)
    omissions: list[str] = []
    removal = None
    excluded_pairs: frozenset[FilePair] = frozenset()
    if include_deletions and group is GroupId.MICRO and kind is ShardPlanKind.DIFF:
        selection = select_micro_diff(
            review.base_tree_path,
            Path(review.repository_root),
            load_pairs(review.id),
            review.map_kind.segments,
        )
        units = micro_diff_units(selection)
        withheld = selection.withheld
        omissions.extend(selection.omissions)
        removal = selection.removal_without_targets
        excluded_pairs = frozenset(selection.pairs) - {diff.pair for diff in selection.diffs}
    else:
        units, withheld = build_units_and_withheld(
            review, omissions=omissions if track_omissions else None
        )
    match kind:
        case ShardPlanKind.DIFF:
            return ShardPlan(
                kind,
                tuple(units),
                tuple(assign_shards(units, DiffShard, limit)),
                withheld=withheld,
                omissions=tuple(omissions),
                removal_without_targets=removal,
                excluded_pairs=excluded_pairs,
            )
        case ShardPlanKind.FILES:
            return ShardPlan(
                kind,
                tuple(units),
                tuple(assign_shards(units, FullTextShard, limit)),
                withheld=withheld,
            )
        case ShardPlanKind.DESIGN:
            origin = review.origin
            if not isinstance(origin, DesignDocOrigin):
                # 設計書の計画を決めるのは出所だけ（plan_kind_of）。型を絞るための分岐
                raise TypeError("設計書の計画は設計書の出所にだけ組めます")
            # 選んだファイルが 0 件ならファイルのシャードは無く、設計書のシャードだけが残る。
            # 設計書の全文はシャードの上限で切らない。上限は assign_shards の単位にだけ掛かる
            design_shards, drifts = _design_shards(review, origin, units, limit)
            return ShardPlan(kind, tuple(units), tuple(design_shards), drifts, withheld)
        case _:
            assert_never(kind)

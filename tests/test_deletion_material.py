"""削除資料を、合成した差分と保存した木で検査する。"""

import json
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from agent_parity_fixtures import _fixed_price
from fakes import (
    RECORD,
    THEMES_MARKER,
    FakeInvoke,
    clear_policy,
    d_finding,
    discovered,
    settings_for,
)
from pr_support import commit_all, git
from review_fakes import break_history
from shard_prompt_support import shard_prompt

from jigane.commands import main
from jigane.commands.exit_codes import EXIT_OK, EXIT_PROCESSING_FAILURE
from jigane.flaky.gates import GATES_FILE, load_gates
from jigane.git.tree_files import MAX_REVIEW_FILE_BYTES
from jigane.groups.definitions import MICRO, SECURITY
from jigane.judgment_map.classification import FilePair, Segment, build_judgment_map
from jigane.judgment_map.configuration import load_config
from jigane.judgment_map.micro_selection import MICRO_DELETION_EXPLANATION, select_micro_diff
from jigane.languages.base import Span
from jigane.llm_runs import claude, codex
from jigane.llm_runs.defaults import resolve_run_defaults
from jigane.llm_runs.prompt_stamp import PromptStamp
from jigane.reviews.catalog import load_review
from jigane.reviews.lifecycle import Review
from jigane.reviews.resolution import resolve_review
from jigane.reviews.review_formats import PAIRS_FILE
from jigane.reviews.stored_pairs import load_pairs
from jigane.skills import adversarial, macro, micro, pipeline, shard_material, sharded, shards
from jigane.skills.assembly import AssemblyInput
from jigane.skills.deletion_material import (
    DeletionMaterial,
    ExcerptLimits,
    build_deletion_materials,
)
from jigane.skills.deletion_references import Side
from jigane.skills.discovery_errors import InputBudgetError
from jigane.skills.launch_prompts import LaunchRole
from jigane.skills.mcp import NO_MCP
from jigane.storage.agent_selection import Agent, save_agent
from jigane.storage.review_error import ReviewError

LIMITS = ExcerptLimits(
    adversarial.EXCERPT_MAX_LINES, adversarial.EXCERPT_MAX_LOCATIONS, adversarial.EXCERPT_MAX_CHARS
)


def _deletion_materials(
    base: Path | None, head: Path, pairs: list[FilePair], segments: list[Segment]
) -> dict[str, DeletionMaterial]:
    return build_deletion_materials(select_micro_diff(base, head, pairs, segments), LIMITS)


def _write(root: Path, path: str, body: str | bytes) -> None:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(body.encode("utf-8") if isinstance(body, str) else body)


def _init_range_repo(root: Path) -> None:
    git(root, "init", "-b", "main")
    git(root, "remote", "add", "origin", "https://github.com/octo/synthetic.git")
    git(root, "commit", "--allow-empty", "-m", "empty")


@pytest.fixture
def trees(tmp_path: Path) -> tuple[Path, Path]:
    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    _write(base, "a.py", "def f():\n    return 1\n")
    return base, head


@pytest.fixture
def deletion_case() -> str:
    return "deletion-only"


@pytest.fixture
def deletion_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    deletion_case: str,
) -> str:
    _init_range_repo(tmp_path)
    _write(tmp_path, "a.py", "def f():\n    return 1\n")
    _write(tmp_path, "b.py", "def unrelated():\n    return 2\n")
    if deletion_case != "deletion-only":
        _write(tmp_path, "caller.py", "from a import f\n\nvalue = f()\n")
        _write(tmp_path, ".env.hidden.py", "from a import f\n\nSECRET_SOURCE = f()\n")
    if deletion_case == "mixed":
        _write(tmp_path, "normal.py", 'value = "前"\n')
    commit_all(tmp_path, "add files")
    (tmp_path / "a.py").unlink()
    if deletion_case == "mixed":
        _write(tmp_path, "normal.py", 'value = "後"\n')
    commit_all(tmp_path, "remove a.py")
    monkeypatch.chdir(tmp_path)
    assert main(["new", "range", "HEAD~1..HEAD", "--name", "deletion", "--json"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["paths"] == (["normal.py"] if deletion_case == "mixed" else [])
    assert record["gates"]["warnings"] == []
    (segment,) = [s for s in record["judgment_map"]["segments"] if s["old_path"] == "a.py"]
    assert segment["old_path"] == "a.py"
    assert segment["old_span"] == {"start_line": 1, "end_line": 2}
    assert segment["kind"] == "behavior_removal"
    return str(record["id"])


def _make_estimate_range(root: Path, path: str, *, remove: bool) -> None:
    _init_range_repo(root)
    _write(root, path, "def removed():\n    return 1\n")
    commit_all(root, "add file")
    if remove:
        (root / path).unlink()
        commit_all(root, "remove file")


@pytest.mark.parametrize("agent", list(Agent))
@pytest.mark.parametrize("case", ["addition", "deletion", "protected", "legacy", "capped"])
def test_micro_estimate_c2_matches_target_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: Agent,
    case: str,
) -> None:
    targets = int(case in {"deletion", "capped"})
    path = "a.py" if targets else ".env.hidden.py"
    _make_estimate_range(tmp_path, path, remove=case != "addition")
    monkeypatch.chdir(tmp_path)
    save_agent(agent)
    monkeypatch.setattr(codex, "platform_supported", lambda: True)
    invoke = Mock(return_value=claude.InvocationResult({"findings": []}, RECORD))
    assert main(["new", "range", "HEAD~1..HEAD", "--name", "c2-estimate", "--json"]) == EXIT_OK
    created = json.loads(capsys.readouterr().out)
    review = load_review(resolve_review(created["id"]))
    warning_line = f"警告: {MICRO_DELETION_EXPLANATION.text}"
    has_c2 = case in {"protected", "legacy"}
    assert [w["explanation"]["text"] for w in created["gates"]["warnings"]] == (
        [MICRO_DELETION_EXPLANATION.text] if has_c2 else []
    )
    history_warning = None
    if case == "legacy":
        # 旧版の保存物には C2 が無い。見積もりは保存された警告に依存しない。
        legacy_gates = {**created["gates"], "format": 4, "warnings": []}
        (review.id.directory() / GATES_FILE).write_text(json.dumps(legacy_gates), encoding="utf-8")
        history_warning = break_history(review)

    args = [str(review.id), "micro"]
    if case == "capped":
        args += ["--max-budget-usd-per-call", "0.00001"]
    assert main(["estimate", *args, "--json"], invoke=invoke) == EXIT_OK
    estimate = json.loads(capsys.readouterr().out)
    assert estimate["target_files"] == len(estimate["prompt_bytes"]) == targets
    assert (estimate["discovery_input_tokens"] > 0) == bool(targets)
    assert ("budget_stop_warning" in estimate) == (case == "capped")
    assert estimate["note"] == (
        f"{micro.ESTIMATE_NOTE}\n{warning_line}" if has_c2 else micro.ESTIMATE_NOTE
    )
    assert estimate["history_warnings"] == (
        [] if history_warning is None else [history_warning.to_json()]
    )

    assert main(["estimate", *args], invoke=invoke) == EXIT_OK
    out = capsys.readouterr().out
    assert out.splitlines().count(warning_line) == int(has_c2)
    if history_warning is not None:
        assert out.splitlines().count(f"警告: {history_warning.text()}") == 1
    if case == "capped":
        assert estimate["budget_stop_warning"] in out
    invoke.assert_not_called()

    status = main(
        ["run", *args, "--json"],
        invoke=invoke,
        is_terminal=lambda: True,
        read_answer=lambda _: "y",
    )
    result = json.loads(capsys.readouterr().out)
    if case == "capped":
        assert status == EXIT_PROCESSING_FAILURE
        assert result["error"]["kind"] == "input_budget"
        invoke.assert_not_called()
    else:
        assert status == EXIT_OK
        assert invoke.call_count == targets
        if targets:
            launch = invoke.call_args.args[0]
            assert launch.prompt.count("### D6 の削除の確認") == 1
            assert "旧側 a.py（1–2 行）" in launch.prompt
            assert estimate["prompt_bytes"] == [len(launch.prompt.encode("utf-8"))]


def test_deleted_body_comes_from_saved_tree(deletion_review: str) -> None:
    review = load_review(resolve_review(deletion_review))
    _write(Path.cwd(), "a.py", "working_tree_only = True\n")
    # changes.diff は表示用のため、本文を省いた保存物に置き換えても局所の組み立ては同じ。
    changes_path = review.id.directory() / "changes.diff"
    changes_path.write_text("--- a/a.py\n+++ /dev/null\n省略（上限）\n", encoding="utf-8")
    selection = select_micro_diff(
        review.base_tree_path,
        Path(review.repository_root),
        load_pairs(review.id),
        review.map_kind.segments,
    )
    result = build_deletion_materials(selection, LIMITS)
    assert set(result) == {"a.py"}
    unit = result["a.py"]
    assert unit.deleted is not None
    assert unit.deleted.lines == ("def f():", "    return 1")
    assert "旧側 a.py（1–2 行）" in unit.text
    assert "working_tree_only" not in unit.text
    assert "unrelated" not in unit.text
    plan = shards.build_plan(review, MICRO, include_deletions=True)
    (shard,) = plan.shards
    assert shard.paths == ["a.py"]
    assert shard.units[0].text == unit.text
    assert shard.size == len(unit.text.encode("utf-8"))
    assert plan.removal_without_targets is None
    assert not shards.build_plan(review, SECURITY, include_deletions=True).units
    assert "def f()" not in macro.verifier_changes(review).text


@pytest.mark.parametrize("agent", list(Agent))
@pytest.mark.parametrize(
    ("deletion_case", "cap_args"),
    [
        ("deletion-only", ()),
        ("deletion-only", ("--max-budget-usd-per-call", "0.5")),
        ("references", ()),
        ("mixed", ()),
    ],
)
def test_deletion_preview_matches_normal_discovery(
    deletion_review: str,
    deletion_case: str,
    cap_args: tuple[str, ...],
    agent: Agent,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fixed_price(monkeypatch)
    monkeypatch.setattr(codex, "platform_supported", lambda: True)
    invoke = Mock(return_value=claude.InvocationResult({"findings": []}, RECORD))
    monkeypatch.setattr(claude, "run", invoke)
    monkeypatch.setattr(codex, "run", invoke)
    args = [deletion_review, "micro", "--json", *cap_args]
    previews = []
    for selected in Agent:
        save_agent(selected)
        assert main(["debug", "prompt", *args]) == EXIT_OK
        page = json.loads(capsys.readouterr().out)
        assert page["next"] is None
        previews.append(page["prompts"])
    assert previews[0] == previews[1]
    (preview,) = previews[0]
    invoke.assert_not_called()

    save_agent(agent)
    assert main(["estimate", *args]) == EXIT_OK
    estimate = json.loads(capsys.readouterr().out)
    assert estimate["target_files"] == (2 if deletion_case == "mixed" else 1)
    assert estimate["prompt_bytes"] == [preview["bytes"]]
    invoke.assert_not_called()
    build_plan = Mock(wraps=shards.build_plan)
    monkeypatch.setattr(shards, "build_plan", build_plan)
    assert main(["run", *args], is_terminal=lambda: True, read_answer=lambda _: "y") == EXIT_OK
    build_plan.assert_called_once()
    invoke.assert_called_once()
    (launch,) = invoke.call_args.args
    assert launch.discovery_group is MICRO
    assert launch.principle is None
    assert launch.policy_role is None
    assert not launch.mcp_configs
    assert not launch.reference_mcp
    assert preview == {
        "role": LaunchRole.DISCOVERY.value,
        "text": launch.prompt,
        "bytes": len(launch.prompt.encode("utf-8")),
    }
    assert "信頼の境界:" in launch.prompt
    assert "### D6 の削除の確認" in launch.prompt
    assert "旧側 a.py（1–2 行）" in launch.prompt
    assert "def f():" in launch.prompt
    assert "return 1" in launch.prompt
    assert ('value = "後"' in launch.prompt) == (deletion_case == "mixed")
    assert "unrelated" not in launch.prompt
    assert "SECRET_SOURCE" not in launch.prompt
    assert launch.read_scope is not None
    review = load_review(resolve_review(deletion_review))
    assert launch.read_scope.root == Path(review.repository_root)
    assert not (launch.read_scope.root / "a.py").exists()
    if deletion_case == "deletion-only":
        assert "収録できる参照候補はありませんでした。" in launch.prompt
    else:
        assert "旧側 caller.py（1–1 行）" in launch.prompt
        assert "新側 caller.py（1–1 行）" in launch.prompt


@pytest.mark.usefixtures("selected_agent")
def test_planned_deletion_body_reaches_fake_discovery(
    deletion_review: str, capsys: pytest.CaptureFixture[str]
) -> None:
    review = load_review(resolve_review(deletion_review))
    clear_policy(review)
    assert main(["estimate", deletion_review, "micro", "--json"]) == 0
    estimate = json.loads(capsys.readouterr().out)
    calls: list[claude.Invocation] = []
    fake = FakeInvoke()

    def invoke(invocation: claude.Invocation) -> claude.InvocationResult:
        calls.append(invocation)
        if invocation.discovery_group is MICRO:
            return claude.InvocationResult({"findings": [d_finding("D6", "a.py")]}, RECORD)
        if THEMES_MARKER in invocation.prompt:
            return claude.InvocationResult({"themes": []}, RECORD)
        return fake(invocation)

    def consent(_: str) -> str:
        assert not calls
        return "y"

    assert (
        main(
            ["run", deletion_review, "micro", "--json"],
            invoke=invoke,
            is_terminal=lambda: True,
            read_answer=consent,
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    (finding,) = report["findings"]
    assert finding["evidence"] == [_location("a.py", 1, 2)]
    assert finding["adjudication"]["verdict"] == "kept"
    launch, rebuttal, judge, triage = calls
    run = pipeline.read_runs(review.id.directory())[MICRO]
    assert run.estimate_stamp is not None
    assert run.estimate_stamp.discovery_usd == estimate["expected"]["discovery_estimate_usd"]
    assert len(estimate["shard_bytes"]) == 1
    assert estimate["prompt_bytes"] == [len(launch.prompt.encode("utf-8"))]
    for invocation in (launch, rebuttal, judge):
        assert invocation.working_directory == Path(review.repository_root)
        assert "旧側 a.py（1–2 行）" in invocation.prompt
        assert "def f()" in invocation.prompt
        assert "return 1" in invocation.prompt
        assert "unrelated" not in invocation.prompt
    for invocation in (rebuttal, judge):
        assert invocation.tools == ("Read",)
        assert not invocation.mcp_configs
        assert not invocation.reference_mcp
    assert "def f()" not in triage.prompt


@pytest.fixture
def partial_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Review:
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "remote", "add", "origin", "https://github.com/octo/synthetic.git")
    _write(tmp_path, "a.py", "def f():\n    return 1\n\ndef g():\n    return 2\n")
    _write(tmp_path, "caller.py", "from a import f\n\nvalue = f()\n")
    _write(tmp_path, "gone.txt", "OTHER_DELETED_BODY\n" * 2_500)
    _write(tmp_path, "ignore.txt", "EXCLUDED_RENAME_CONTENT\n" * 10)
    _write(tmp_path, "binary.txt", b"\0BINARY_CONTENT\n" + b"a\n" * 10 + b"before\n")
    _write(tmp_path, ".jigane.toml", 'exclude = ["ignore.txt"]\n')
    commit_all(tmp_path, "add files")
    _write(tmp_path, "a.py", "def g():\n    return 2\n")
    _write(tmp_path, "binary.txt", b"\0BINARY_CONTENT\n" + b"a\n" * 10 + b"after\n")
    (tmp_path / "gone.txt").unlink()
    (tmp_path / "ignore.txt").rename(tmp_path / "visible.txt")
    _write(tmp_path, "visible.txt", "EXCLUDED_RENAME_CONTENT\n" * 10 + "changed\n")
    commit_all(tmp_path, "remove code")
    monkeypatch.chdir(tmp_path)
    assert main(["new", "range", "HEAD~1..HEAD", "--name", "partial", "--json"]) == 0
    return load_review(resolve_review(json.loads(capsys.readouterr().out)["id"]))


def test_partial_deletion_requires_its_shards_new_lines_and_hides_excluded_diff(
    partial_review: Review,
) -> None:
    review = partial_review
    assembly = AssemblyInput.load(review)
    location = _location("a.py", 1, 2)
    caller = _location("caller.py", 1, 1)
    partial = d_finding("D6", "a.py")
    fake = FakeInvoke()
    discovery: list[claude.Invocation] = []

    def invoke(invocation: claude.Invocation) -> claude.InvocationResult:
        if THEMES_MARKER in invocation.prompt:
            assert "OTHER_DELETED_BODY" not in invocation.prompt
            return claude.InvocationResult({"themes": []}, RECORD)
        scope = invocation.read_scope
        assert scope is not None
        assert scope.root == Path(review.repository_root)
        assert {"ignore.txt", "visible.txt", "binary.txt"} <= scope.excluded_paths
        assert "EXCLUDED_RENAME_CONTENT" not in invocation.prompt
        assert "BINARY_CONTENT" not in invocation.prompt
        if invocation.discovery_group is MICRO:
            discovery.append(invocation)
            findings = []
            if "新側 caller.py（1–1 行）" in invocation.prompt:
                findings = [
                    {**partial, "evidence": [location, caller]},
                    {**partial, "claim": "out of range", "evidence": [_location("a.py", 4, 5)]},
                    {**partial, "claim": "reversed range", "evidence": [_location("a.py", 2, 1)]},
                    {
                        **partial,
                        "claim": "other shard",
                        "evidence": [location, _location("gone.txt", 1, 1)],
                    },
                    {**partial, "claim": "only a reference", "evidence": [caller]},
                ]
            return claude.InvocationResult({"findings": findings}, RECORD)
        reply = fake(invocation)
        for item in (reply.structured_output or {})["items"]:
            for key in {"checked", "recheck"} & item.keys():
                item[key] = [location, caller]
        return reply

    settings = settings_for(invoke)
    planned = sharded.plan_shards(assembly, MICRO, NO_MCP, settings.budget)
    assert planned.plan.target_paths == {"a.py", "gone.txt"}
    assert len(planned.prompts) == 2
    result = micro.run_micro(assembly, settings)
    assert sorted(call.prompt for call in discovery) == sorted(planned.prompts)
    assert result.run_state.dropped_outside_shard == 1
    assert result.run_state.unverified_candidates == 3
    assert len(fake.calls) == 2
    for invocation in fake.calls:
        assert "OTHER_DELETED_BODY" not in invocation.prompt
        assert "新側 a.py（1–2 行）" in invocation.prompt
        assert "新側 caller.py（1–1 行）" in invocation.prompt
    assert sum(finding.finding.adjudication is not None for finding in result.findings) == 1


def test_references_remain_with_deleted_body_before_shard_assignment(
    trees: tuple[Path, Path],
) -> None:
    base, head = trees
    _write(base, "caller.py", "from a import f\n\nvalue = f()\n")
    _write(head, "caller.py", "# shifted\nfrom a import f\n\nvalue = f()\n")
    _write(base, "unrelated.py", "from other import f\nvalue = f()\n")
    deletion = _deletion_materials(base, head, [FilePair("a.py", None)], [])["a.py"]
    assert [(part.side, part.path, part.start) for part in deletion.references] == [
        (Side.OLD, "caller.py", 1),
        (Side.NEW, "caller.py", 2),
        (Side.OLD, "caller.py", 3),
        (Side.NEW, "caller.py", 4),
    ]
    _write(head, "normal.py", "x" * shards.SHARD_BYTES)
    units = shards.micro_diff_units(
        select_micro_diff(base, head, [FilePair("a.py", None), FilePair(None, "normal.py")], [])
    )
    chosen = shards.assign_shards(units, shards.DiffShard)
    assert len(chosen) == 2
    deletion_shard = next(shard for shard in chosen if shard.paths == ["a.py"])
    assert deletion_shard.size == len(deletion.text.encode("utf-8"))
    assert not next(unit for unit in units if unit.path == "normal.py").deletion_excerpts
    assert "新側 caller.py（4–4 行）" in deletion_shard.units[0].text
    assert "unrelated" not in deletion_shard.units[0].text


@pytest.mark.parametrize(
    ("destination", "head_text", "label"),
    [
        ("renamed.py", "from a import f\n", "新側にも参照候補あり"),
        ("caller.py", "replacement = 2\n", "新側で対応する参照候補は見つからず"),
        ("caller.py", "from a import (\n", "新側との比較不可"),
        (None, None, "参照元も削除"),
    ],
)
def test_comparison_uses_saved_pair(
    trees: tuple[Path, Path], destination: str | None, head_text: str | None, label: str
) -> None:
    base, head = trees
    _write(base, "caller.py", "from a import f\n")
    if destination is not None and head_text is not None:
        _write(head, destination, head_text)
    deletion = _deletion_materials(
        base, head, [FilePair("a.py", None), FilePair("caller.py", destination)], []
    )["a.py"]
    assert label in deletion.text
    assert deletion.references[0].path == "caller.py"
    if label == "新側との比較不可" or destination is None:
        assert len(deletion.references) == 1
    else:
        assert deletion.references[1].path == destination
        assert head_text is not None
        assert deletion.references[1].lines == (head_text.strip(),)


def test_partial_deletion_matches_removed_declaration(trees: tuple[Path, Path]) -> None:
    base, head = trees
    _write(base, "a.py", "def f():\n    return 1\n\ndef g():\n    return 2\n")
    _write(head, "a.py", "def g():\n    return 2\n")
    for root in (base, head):
        _write(root, "other.py", "from a import g\n")
        _write(root, "caller.py", "import a\nvalue = a.f()\n")
    pairs = [FilePair("a.py", "a.py")]
    judgment_map = build_judgment_map(base, head, pairs, load_config(base))
    result = _deletion_materials(base, head, pairs, judgment_map.segments)["a.py"]
    assert result.deleted is None
    assert {part.path for part in result.references} == {"caller.py"}
    assert all(part.lines == ("value = a.f()",) for part in result.references)


def test_filters_old_bodies_and_both_names_of_reference_sources(trees: tuple[Path, Path]) -> None:
    base, head = trees
    _write(base, ".jigane.toml", 'exclude = ["generated/*"]\n')
    _write(head, ".jigane.toml", "exclude = []\n")
    excluded = {
        ".env.hidden.py": b"from a import f\nsecret_marker = True\n",
        "generated/drop.py": b"from a import f\nexcluded_marker = True\n",
        "binary.py": b"from a import f\n\x00binary_marker\n",
        "invalid.py": b"from a import f\n\xfeinvalid_marker\n",
        "large.py": b"from a import f\n# large_marker" + b" " * MAX_REVIEW_FILE_BYTES,
    }
    for path, body in excluded.items():
        _write(base, path, body)
    _write(base, "renamed_to_excluded.py", "from a import f # renamed_marker\n")
    _write(base, "empty.py", "")
    _write(head, "generated/renamed.py", "from a import f # renamed_marker\n")
    pairs = [FilePair("a.py", None), FilePair("empty.py", None)]
    pairs.extend(FilePair(path, None) for path in excluded)
    pairs.append(FilePair("renamed_to_excluded.py", "generated/renamed.py"))
    selection = select_micro_diff(base, head, pairs, [])
    result = build_deletion_materials(selection, LIMITS)
    assert set(result) == {"a.py", "empty.py"}
    assert selection.withheld == (".env.hidden.py",)
    assert len(selection.omissions) == 5
    assert not result["a.py"].references
    assert "空のファイル" in result["empty.py"].text
    assert "1–0" not in result["empty.py"].text


def test_does_not_follow_links_out_of_either_tree(
    trees: tuple[Path, Path], tmp_path: Path
) -> None:
    base, head = trees
    _write(tmp_path, "outside.py", "from a import f # outside_marker\n")
    (base / "linked.py").symlink_to(tmp_path / "outside.py")
    _write(base, "caller.py", "from a import f\n")
    (head / "caller.py").symlink_to(tmp_path / "outside.py")
    pairs = [FilePair("a.py", None), FilePair("linked.py", None)]
    selection = select_micro_diff(base, head, pairs, [])
    result = build_deletion_materials(selection, LIMITS)
    assert set(result) == {"a.py"}
    assert len(selection.omissions) == 1
    unit = result["a.py"]
    assert all(part.side is Side.OLD for part in unit.references)
    assert "新側との比較不可" in unit.text
    assert "outside_marker" not in unit.text


def test_keeps_remaining_references_first_and_records_limit(trees: tuple[Path, Path]) -> None:
    base, head = trees
    for path in ("b.py", "c.py", "d.py", "e.py"):
        _write(base, path, "from a import f\n")
    _write(head, "b.py", "removed = True\n")
    for path in ("c.py", "d.py", "e.py"):
        _write(head, path, "from a import f\n")
    unit = _deletion_materials(base, head, [FilePair("a.py", None)], [])["a.py"]
    assert {part.path for part in unit.references} == {"c.py", "d.py", "e.py"}
    assert unit.omitted_references == 1


def test_excerpt_sides_share_line_and_character_limits(trees: tuple[Path, Path]) -> None:
    base, head = trees
    for root in (base, head):
        _write(root, "caller.py", "from a import (\n    f,\n" + "    # context\n" * 40 + ")\n")
    _write(base, "long.py", "from a import f # " + "x" * LIMITS.characters + "\n")
    unit = _deletion_materials(base, head, [FilePair("a.py", None)], [])["a.py"]
    assert [(item.side, item.start, item.end) for item in unit.references] == [
        (Side.OLD, 1, 20),
        (Side.NEW, 1, 20),
    ]
    assert unit.omitted_references == 1
    assert "long.py" not in unit.text


@pytest.mark.parametrize("split_call", [True, False])
def test_omitted_reference_does_not_hide_an_excerpt(
    trees: tuple[Path, Path], *, split_call: bool
) -> None:
    base, head = trees
    _write(base, "deleted.py", "class Alias:\n    pass\n")
    _write(base, "caller.py", "from deleted import Alias\nresult: Alias = Alias()\n")
    long_comment = " # " + "x" * (LIMITS.characters + 1)
    new_use = (
        f"result: Alias{long_comment}\nresult = Alias()\n"
        if split_call
        else f"result: Alias = Alias(){long_comment}\n"
    )
    _write(head, "caller.py", f"from deleted import Alias\n{new_use}")
    pairs = [FilePair("deleted.py", None), FilePair("caller.py", "caller.py")]

    material = _deletion_materials(base, head, pairs, [])["deleted.py"]

    expected = [(Side.OLD, 1), (Side.NEW, 1)]
    if split_call:
        expected.extend([(Side.OLD, 2), (Side.NEW, 3)])
    assert [(excerpt.side, excerpt.start) for excerpt in material.references] == expected
    assert material.omitted_references == 1


def test_old_tree_missing_requires_refresh(trees: tuple[Path, Path]) -> None:
    _, head = trees
    with pytest.raises(ReviewError, match="refresh"):
        select_micro_diff(head / "missing", head, [FilePair("a.py", None)], [])


@pytest.mark.parametrize(
    ("deleted", "caller", "definition", "use"),
    [
        (
            "Widget.java",
            "Client.java",
            "public class Widget {}\n",
            "class Client {\n    Widget value;\n}\n",
        ),
        (
            "Widget.cs",
            "Client.cs",
            "public class Widget {}\n",
            "class Client {\n    Widget value;\n}\n",
        ),
        (
            "Widget.swift",
            "Client.swift",
            "struct Widget {}\n",
            "struct Client {\n    let value: Widget\n}\n",
        ),
        (
            "widget.py",
            "client.py",
            "class Widget: pass\n",
            "from widget import Widget\ndef use(value: Widget): pass\n",
        ),
    ],
)
def test_type_reference_from_adapter(
    trees: tuple[Path, Path], deleted: str, caller: str, definition: str, use: str
) -> None:
    base, head = trees
    _write(base, deleted, definition)
    for root in (base, head):
        _write(root, caller, use)
    result = _deletion_materials(base, head, [FilePair(deleted, None)], [])
    new = [part for part in result[deleted].references if part.side is Side.NEW]
    assert any(
        part.path == caller and part.start == 2 and "Widget" in part.lines[0] for part in new
    )


def test_moved_declaration_is_presented_with_its_destination(trees: tuple[Path, Path]) -> None:
    base, head = trees
    _write(head, "replacement.py", "# moved\ndef f():\n    return 1\n")
    pairs = [FilePair("a.py", None), FilePair(None, "replacement.py")]
    units = shards.micro_diff_units(select_micro_diff(base, head, pairs, []))
    deletion = next(unit for unit in units if unit.path == "a.py")
    assert "新側に同じシグネチャの宣言候補あり" in deletion.text
    assert "新側 replacement.py（2–2 行）" in deletion.text
    assert {part.side for part in deletion.deletion_excerpts} == {Side.OLD, Side.NEW}


def _location(path: str, start: int, end: int) -> dict[str, int | str]:
    return {"path": path, "start_line": start, "end_line": end}


@pytest.fixture
def indexed_deletion(trees: tuple[Path, Path]) -> shard_material.DeletionEvidence:
    base, head = trees
    _write(base, "a.py", "def f():\n    return 1\n\nOTHER_LINE = True\n")
    _write(base, "caller.py", "from a import f\n\nvalue = f()\n")
    _write(head, "caller.py", "# new side\nfrom a import f\n\nvalue = f()\n")
    _write(base, "other.txt", "OTHER_DELETED_BODY\n")
    units = shards.micro_diff_units(
        select_micro_diff(base, head, [FilePair("a.py", None), FilePair("other.txt", None)], [])
    )
    return shard_material.deletion_evidence(units, head)


@pytest.mark.parametrize(("viewpoint", "roles"), [("D6", 2), ("M2", 3)])
def test_candidate_uses_bounded_rows_in_each_verifier_role(
    trees: tuple[Path, Path],
    indexed_deletion: shard_material.DeletionEvidence,
    viewpoint: str,
    roles: int,
) -> None:
    location = _location("a.py", 1, 2)
    candidate = {
        **discovered(viewpoint, "a.py"),
        "evidence": [location, _location("caller.py", 2, 2)],
    }
    fake = FakeInvoke()

    def invoke(invocation: claude.Invocation) -> claude.InvocationResult:
        reply = fake(invocation)
        for item in (reply.structured_output or {})["items"]:
            for key in {"checked", "recheck"} & item.keys():
                item[key] = [location]
        return reply

    outcome = adversarial.verify(
        [candidate],
        group=MICRO,
        changes="- a.py\n- other.txt",
        working_directory=trees[1],
        settings=settings_for(invoke),
        deletion_evidence_for=lambda _: indexed_deletion,
    )
    assert len(outcome.findings) == 1
    assert len(fake.calls) == roles
    for invocation in fake.calls:
        assert invocation.working_directory == trees[1]
        assert "旧側 a.py（1–2 行）" in invocation.prompt
        assert "新側 caller.py（2–2 行）" in invocation.prompt
        assert "OTHER_LINE" not in invocation.prompt
        assert "OTHER_DELETED_BODY" not in invocation.prompt


@pytest.mark.parametrize("stage", ["checked", "recheck"])
def test_roles_cannot_cite_old_lines_outside_the_candidate(
    trees: tuple[Path, Path], indexed_deletion: shard_material.DeletionEvidence, stage: str
) -> None:
    location = _location("a.py", 1, 2)
    fake = FakeInvoke()

    def invoke(invocation: claude.Invocation) -> claude.InvocationResult:
        reply = fake(invocation)
        for item in (reply.structured_output or {})["items"]:
            for key in {"checked", "recheck"} & item.keys():
                item[key] = [_location("a.py", 4, 4) if key == stage else location]
        return reply

    outcome = adversarial.verify(
        [discovered("D6", "a.py")],
        group=MICRO,
        changes="",
        working_directory=trees[1],
        settings=settings_for(invoke),
        deletion_evidence_for=lambda _: indexed_deletion,
    )
    assert not outcome.findings
    assert [item.reason for item in outcome.unverified] == [
        adversarial.UnverifiedReason.MATERIALS_MISSING
    ]
    assert len(fake.calls) == (1 if stage == "checked" else 2)


@pytest.mark.parametrize(
    "locations",
    [
        [_location("caller.py", 2, 2)],
        [_location("a.py", 10, 10)],
        [_location("a.py", 1, 2), _location("caller.py", 1, 1)],
        [_location("a.py", 1, 2), _location("excluded.py", 1, 1)],
    ],
)
def test_missing_presentation_leaves_candidate_unverified_before_launch(
    trees: tuple[Path, Path],
    indexed_deletion: shard_material.DeletionEvidence,
    locations: list[dict[str, Any]],
) -> None:
    fake = FakeInvoke()
    outcome = adversarial.verify(
        [{**discovered("D6"), "evidence": locations}],
        group=MICRO,
        changes="",
        working_directory=trees[1],
        settings=settings_for(fake),
        deletion_evidence_for=lambda _: indexed_deletion,
    )
    assert not fake.calls
    assert [item.reason for item in outcome.unverified] == [
        adversarial.UnverifiedReason.MATERIALS_MISSING
    ]


def test_old_path_reused_in_new_tree_is_new_side_only(trees: tuple[Path, Path]) -> None:
    base, head = trees
    _write(head, "a.py", "replacement = True\n")
    units = shards.micro_diff_units(
        select_micro_diff(base, head, [FilePair("a.py", None), FilePair(None, "a.py")], [])
    )
    evidence = shard_material.deletion_evidence(units, head)
    (excerpt,) = evidence.excerpts([_location("a.py", 1, 1)])
    assert (excerpt.side, excerpt.lines) == (Side.NEW, ("replacement = True",))
    assert not evidence.excerpts([_location("a.py", 1, 2)])


@pytest.mark.parametrize("with_deletion", [False, True])
def test_protected_reference_filter_follows_deletion_candidate(
    trees: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, *, with_deletion: bool
) -> None:
    base, head = trees
    _write(base, "changed.py", "value = 1\n")
    _write(head, "changed.py", "value = 2\n")
    pairs = [FilePair("changed.py", "changed.py")]
    normal = {
        **discovered("D6", "changed.py"),
        "evidence": [_location("changed.py", 1, 1), _location("supplemental.txt", 1, 1)],
    }
    findings = [normal]
    if with_deletion:
        _write(base, "gone.py", "value = 3\n")
        pairs.append(FilePair("gone.py", None))
        findings.append(
            {
                **discovered("D6", "gone.py"),
                "claim": "deletion with a protected reference",
                "evidence": [_location("gone.py", 1, 1), _location("supplemental.txt", 1, 1)],
            }
        )
    monkeypatch.setattr(sharded, "protected_read_path", lambda path: path == "supplemental.txt")
    units = tuple(shards.micro_diff_units(select_micro_diff(base, head, pairs, [])))
    shard = shards.DiffShard(units)
    plan = shards.ShardPlan(shards.ShardPlanKind.DIFF, units, (shard,))

    candidates, outside = sharded._prepare(
        [sharded._ShardResult(0, tuple(findings), None, PromptStamp("test", 0))],
        plan,
        head,
        pipeline.DropCounts(),
        [()],
        finder_keys=frozenset(normal),
    )

    assert [item.finding["claim"] for item in candidates] == [normal["claim"]]
    assert candidates[0].evidence is None
    assert outside == int(with_deletion)


def test_candidate_excerpts_obey_all_existing_limits(trees: tuple[Path, Path]) -> None:
    base, head = trees
    _write(base, "a.py", "# long " + "…" * LIMITS.characters + "\n# row\n" * LIMITS.lines)
    units = shards.micro_diff_units(select_micro_diff(base, head, [FilePair("a.py", None)], []))
    evidence = shard_material.deletion_evidence(units, head)
    assert not evidence.excerpts([_location("a.py", 1, 1)])
    assert not evidence.excerpts([_location("a.py", 1, LIMITS.lines + 1)])
    assert not evidence.excerpts([_location("a.py", n, n) for n in range(2, LIMITS.locations + 3)])
    (excerpt,) = evidence.excerpts([_location("a.py", 2, LIMITS.lines + 1)])
    assert len(excerpt.lines) == LIMITS.lines


def test_c2_selects_the_first_old_path_and_line(trees: tuple[Path, Path]) -> None:
    base, head = trees
    _write(base, "a.py", "def f(): pass\n\ndef g(): pass\n")
    _write(base, "z.py", "def last(): pass\n")
    _write(base, ".jigane.toml", 'exclude = ["a.py", "z.py"]\n')
    pairs = [FilePair("z.py", None), FilePair("a.py", None)]
    last_path, first_path = build_judgment_map(base, head, pairs, load_config(head)).segments
    later_line = replace(first_path, old_span=Span(3, 3))
    selection = select_micro_diff(base, head, pairs, [last_path, later_line, first_path])
    anchor = selection.removal_without_targets
    assert not selection.diffs
    assert anchor is not None
    assert anchor.old_path == "a.py"
    assert anchor.old_span is not None
    assert anchor.old_span.start_line == 1
    assert select_micro_diff(base, head, [], []).removal_without_targets is None


def test_c2_candidate_is_absent_when_the_selected_prompt_exceeds_budget(
    deletion_review: str,
) -> None:
    review = load_review(resolve_review(deletion_review))
    plan = shards.build_plan(review, MICRO, include_deletions=True)
    (shard,) = plan.shards
    prompt = shard_prompt(MICRO, AssemblyInput.load(review), shard, 1, 1)
    budget = resolve_run_defaults(MICRO, None, max_budget_usd=0.00001).budget
    assert sharded._any_prompt_stops([prompt], budget)
    assert plan.removal_without_targets is None
    assert review.gates is not None
    assert not review.gates.warnings
    fake = FakeInvoke()
    with pytest.raises(InputBudgetError):
        micro.run_micro(AssemblyInput.load(review), replace(settings_for(fake), budget=budget))
    assert not fake.calls


def test_c2_keeps_a_removal_with_an_old_path_but_no_lines(trees: tuple[Path, Path]) -> None:
    base, head = trees
    _write(base, ".env", "")
    pairs = [FilePair(".env", None)]
    (segment,) = build_judgment_map(base, head, pairs, load_config(base)).segments
    assert segment.old_span is None
    selection = select_micro_diff(base, head, pairs, [segment])
    assert not selection.diffs
    assert selection.removal_without_targets == segment


def test_new_and_refresh_keep_only_the_current_micro_deletion_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "remote", "add", "origin", "https://github.com/octo/synthetic.git")
    _write(repo, ".env.hidden.py", "def removed(): pass\n")
    _write(repo, "z.key", "synthetic protected file\n")
    commit_all(repo, "add protected file")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / ".env.hidden.py").unlink()
    (repo / "z.key").unlink()
    commit_all(repo, "remove protected file")
    monkeypatch.chdir(repo)
    assert main(["new", "range", f"{base}..main", "--name", "c2", "--json"]) == 0
    created = json.loads(capsys.readouterr().out)
    review_id = resolve_review(created["id"])
    [warning] = created["gates"]["warnings"]
    assert created["gates"]["format"] == 5
    assert set(warning) == {"id", "number", "source", "path", "line", "excerpt", "explanation"}
    assert (warning["id"], warning["source"], warning["number"]) == (
        "MICRO-DELETION-UNREVIEWED",
        "micro_selection",
        "W1",
    )
    assert (warning["path"], warning["line"], warning["excerpt"]) == (".env.hidden.py", 1, "")
    saved_path = review_id.directory() / GATES_FILE
    first_saved = json.loads(saved_path.read_text(encoding="utf-8"))
    gates = load_gates(review_id.directory())
    assert gates is not None
    assert gates.to_json() == first_saved == created["gates"]
    assembly = AssemblyInput.load(load_review(review_id))
    first = sharded.plan_shards(assembly, MICRO, NO_MCP, None).plan
    assert first.removal_without_targets is not None
    settings = settings_for(lambda _: pytest.fail("対象なしで起動しました"))
    assert "対象がないため、発見役は起動しませんでした" in (
        micro.run_micro(assembly, settings).notice or ""
    )
    assert main(["show", created["id"]]) == 0
    assert "W1 MICRO-DELETION-UNREVIEWED .env.hidden.py:1（変更前）" in capsys.readouterr().out
    assert main(["refresh", created["id"], "--json"]) == 0
    unchanged = json.loads(capsys.readouterr().out)
    assert not unchanged["updated"]
    assert unchanged["review"]["gates"] == first_saved

    _write(repo, "normal.py", "x = 1\n")
    commit_all(repo, "add reviewable target")
    assert main(["refresh", created["id"], "--json"]) == 0
    refreshed = json.loads(capsys.readouterr().out)
    assert refreshed["updated"]
    assert refreshed["review"].keys() == created.keys()
    assert refreshed["review"]["gates"].keys() == created["gates"].keys()
    assert not refreshed["review"]["gates"]["warnings"]
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    assert saved == {**first_saved, "warnings": []}
    assert FilePair(".env.hidden.py", None) in load_pairs(review_id)
    recovered = shards.build_plan(load_review(review_id), MICRO, include_deletions=True)
    assert [unit.path for unit in recovered.units] == ["normal.py"]
    assert recovered.removal_without_targets is None


def test_new_without_removal_and_without_micro_targets_has_no_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "remote", "add", "origin", "https://github.com/octo/synthetic.git")
    git(tmp_path, "commit", "--allow-empty", "-m", "empty")
    _write(tmp_path, "z.key", "synthetic protected file\n")
    commit_all(tmp_path, "add protected file")
    monkeypatch.chdir(tmp_path)
    assert main(["new", "range", "HEAD~1..HEAD", "--name", "addition", "--json"]) == 0
    created = json.loads(capsys.readouterr().out)
    plan = shards.build_plan(
        load_review(resolve_review(created["id"])), MICRO, include_deletions=True
    )
    assert not plan.units
    assert not created["gates"]["warnings"]


@pytest.mark.parametrize("missing", ["old_tree", "pairs"])
def test_old_diff_record_rebuilds_missing_inputs_on_refresh(
    deletion_review: str, missing: str, capsys: pytest.CaptureFixture[str]
) -> None:
    review_id = resolve_review(deletion_review)
    review = load_review(review_id)
    base_tree = review.base_tree_path
    assert base_tree is not None
    if missing == "old_tree":
        shutil.rmtree(base_tree)
    else:
        (review_id.directory() / PAIRS_FILE).unlink()
    with pytest.raises(ReviewError, match="refresh"):
        shards.build_plan(load_review(review_id), MICRO, include_deletions=True)
    assert main(["refresh", deletion_review, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["updated"]
    rebuilt = shards.build_plan(load_review(review_id), MICRO, include_deletions=True)
    assert [unit.path for unit in rebuilt.units] == ["a.py"]
    assert "return 1" in rebuilt.units[0].text

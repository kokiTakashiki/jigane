import json
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import RECORD_ROW, MicroFake, settings_for

from jigane.commands import main
from jigane.commands.exit_codes import EXIT_OK, EXIT_PROCESSING_FAILURE
from jigane.commands.subcommands.run import plan_of, run_group, run_review
from jigane.groups.definitions import MICRO, SECURITY, GroupId
from jigane.llm_runs.cost import UNREPORTED, Cost, LimitSubstitute, Measured
from jigane.reviews.catalog import load_review
from jigane.reviews.lifecycle import create_feature_review
from jigane.reviews.resolution import resolve_review
from jigane.skills import pipeline
from jigane.skills.assembly import AssemblyInput
from jigane.skills.estimator import estimate_of
from jigane.skills.group_expectation import (
    DEFAULT_VERIFIER_MULTIPLIER,
    GroupExpectation,
    VerifierMultiplierSource,
    read_expectation,
)
from jigane.skills.launch_prompts import LaunchInput
from jigane.skills.mcp import NO_MCP
from jigane.skills.pipeline import ESTIMATE_COUNTING_VERSION

OLDER_RUNS = '{"format": 3, "micro": {}}'


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n" * 50, encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def _ran_micro(root: Path, name: str) -> pipeline.GroupRun:
    review_id = str(create_feature_review(root, ["src"], name=name).id)
    assert run_review(review_id, MICRO, invoke=MicroFake({1: []})) == EXIT_OK
    run = pipeline.read_runs(load_review(resolve_review(review_id)).id.directory()).get(MICRO)
    assert run is not None
    return run


def _restamp(
    root: Path,
    name: str,
    stamp: pipeline.EstimateStamp,
    *,
    group: GroupId = MICRO,
    extra_cost: Cost | None = None,
) -> None:
    review = load_review(resolve_review(f"{root.name}:{name}"))
    directory = review.id.directory()
    run = pipeline.read_runs(directory)[MICRO]
    if extra_cost is not None:
        [row] = run.invocations or ()
        extra = replace(row, record=replace(row.record, cost=extra_cost))
        run = replace(run, invocations=(row, extra))
    pipeline.write_runs(directory, {group: replace(run, estimate_stamp=stamp)})


def _expectation(root: Path) -> GroupExpectation:
    review = create_feature_review(root, ["src"], name="reader")
    budget = settings_for(MicroFake({1: []})).budget
    estimate = estimate_of(LaunchInput(AssemblyInput.load(review), MICRO, budget=budget))
    return read_expectation(estimate, budget, review, MICRO)


def test_run_writes_estimate_and_counting_version_to_the_round_record(root: Path) -> None:
    stamp = _ran_micro(root, "one").estimate_stamp

    assert stamp is not None
    assert stamp.discovery_usd > 0
    assert stamp.counting_version == ESTIMATE_COUNTING_VERSION


def test_record_without_the_fields_reads_as_no_estimate() -> None:
    run = pipeline.ShardedGroupRun.from_json({"ran_at": "2026-01-01T00:00:00+00:00"})

    assert run.estimate_stamp is None
    assert pipeline.EstimateStamp.from_json({pipeline.ESTIMATE_USD_KEY: 1.0}) is None


@pytest.mark.parametrize(
    "stored",
    [
        {"discovery_estimate_usd": True, "estimate_version": 1},
        {"discovery_estimate_usd": 0.1, "estimate_version": True},
        {"discovery_estimate_usd": 0.1, "estimate_version": "1"},
        {"discovery_estimate_usd": 0.1, "estimate_version": 1.5},
        {"discovery_estimate_usd": "0.1", "estimate_version": 1},
    ],
)
def test_stamp_with_a_non_numeric_field_reads_as_no_estimate(stored: dict[str, object]) -> None:
    assert pipeline.EstimateStamp.from_json(stored) is None


def test_stamp_is_not_kept_in_others_and_keeps_the_stored_field_names() -> None:
    run = pipeline.ShardedGroupRun.from_json(
        {"discovery_estimate_usd": 0.25, "estimate_version": 1, "unknown": 1}
    )

    assert run.estimate_stamp == pipeline.EstimateStamp(0.25, 1)
    assert run.others == {"unknown": 1}
    stored = run.to_json()
    assert stored["discovery_estimate_usd"] == 0.25
    assert stored["estimate_version"] == 1


def test_stamp_survives_a_round_trip_of_runs_json(root: Path) -> None:
    run = _ran_micro(root, "one")
    restored = pipeline.ShardedGroupRun.from_json(run.to_json())

    assert restored.estimate_stamp == run.estimate_stamp


def test_multiplier_is_actual_cost_over_the_discovery_estimate(root: Path) -> None:
    run = _ran_micro(root, "one")
    _restamp(root, "one", pipeline.EstimateStamp(0.04, ESTIMATE_COUNTING_VERSION, "claude"))

    result = _expectation(root)

    assert result.source is VerifierMultiplierSource.RUN_RECORDS
    assert result.multiplier == pytest.approx(run.cost_usd / 0.04)


@pytest.mark.usefixtures("selected_agent")
def test_normal_estimate_and_run_skip_older_sibling_runs(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = _ran_micro(root, "sample")
    capsys.readouterr()
    _restamp(root, "sample", pipeline.EstimateStamp(0.04, ESTIMATE_COUNTING_VERSION, "claude"))
    older = create_feature_review(root, ["src"], name="older")
    older_runs = older.id.directory() / "runs.json"
    older_runs.write_text(OLDER_RUNS, encoding="utf-8")
    reader = create_feature_review(root, ["src"], name="reader")
    args = [str(reader.id), "micro", "--json"]
    fake = MicroFake({1: []})

    assert main(["estimate", *args], invoke=fake) == EXIT_OK
    expected = json.loads(capsys.readouterr().out)["expected"]
    multiplier = run.cost_usd / 0.04
    assert expected["verifier_multiplier_source"] == "run_records"
    assert expected["verifier_multiplier"] == pytest.approx(multiplier)

    assert (
        main(["run", *args], invoke=fake, is_terminal=lambda: True, read_answer=lambda _: "n")
        == EXIT_PROCESSING_FAILURE
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out)["error"]["kind"] == "consent_declined"
    assert f"群の見込み: {expected['total_usd']:.4f} USD" in captured.err
    assert f"検証役の倍率 {multiplier:.2f}" in captured.err
    assert not fake.calls
    assert not (reader.id.directory() / "runs.json").exists()
    assert older_runs.read_text(encoding="utf-8") == OLDER_RUNS


@pytest.mark.usefixtures("selected_agent")
@pytest.mark.parametrize("command", ["estimate", "run"])
@pytest.mark.parametrize(
    ("sibling", "stored", "kind", "reason"),
    [
        (False, OLDER_RUNS, "review", "jigane new"),
        (
            True,
            json.dumps(
                {
                    "format": pipeline.RUNS_FORMAT,
                    "micro": {"invocations": [{**RECORD_ROW, "started_at": "invalid timestamp"}]},
                }
            ),
            "invalid_input",
            "invalid timestamp",
        ),
    ],
    ids=["older-target", "broken-current-sibling"],
)
def test_normal_entrypoints_preserve_run_record_diagnostics(
    root: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    stored: str,
    kind: str,
    reason: str,
    *,
    sibling: bool,
) -> None:
    reader = create_feature_review(root, ["src"], name="reader")
    review = create_feature_review(root, ["src"], name="sibling") if sibling else reader
    (review.id.directory() / "runs.json").write_text(stored, encoding="utf-8")
    fake = MicroFake({1: []})

    assert (
        main(
            [command, str(reader.id), "micro", "--json"],
            invoke=fake,
            is_terminal=lambda: True,
            read_answer=lambda _: pytest.fail("unexpected consent prompt"),
        )
        == EXIT_PROCESSING_FAILURE
    )
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["kind"] == kind
    assert reason in error["reason"]
    assert not fake.calls


@pytest.mark.parametrize(
    ("stamp", "group", "extra_cost"),
    [
        (pipeline.EstimateStamp(0.001, 1, "claude"), MICRO, None),
        (pipeline.EstimateStamp(0.001, ESTIMATE_COUNTING_VERSION), MICRO, None),
        (pipeline.EstimateStamp(0.001, ESTIMATE_COUNTING_VERSION + 1, "claude"), MICRO, None),
        (pipeline.EstimateStamp(0.001, ESTIMATE_COUNTING_VERSION, "claude"), SECURITY, None),
        (
            pipeline.EstimateStamp(0.001, ESTIMATE_COUNTING_VERSION, "claude"),
            MICRO,
            LimitSubstitute(0.5),
        ),
        (pipeline.EstimateStamp(0.001, ESTIMATE_COUNTING_VERSION, "claude"), MICRO, UNREPORTED),
    ],
    ids=["v1", "no-agent", "future", "other-group", "substitute", "unreported"],
)
def test_ineligible_rounds_are_not_mixed(
    root: Path, stamp: pipeline.EstimateStamp, group: GroupId, extra_cost: Cost | None
) -> None:
    run = _ran_micro(root, "current")
    _ran_micro(root, "old")
    _restamp(root, "current", pipeline.EstimateStamp(0.05, ESTIMATE_COUNTING_VERSION, "claude"))
    _restamp(root, "old", stamp, group=group, extra_cost=extra_cost)

    assert _expectation(root).multiplier == pytest.approx(run.cost_usd / 0.05)


def test_read_expectation_defaults_the_multiplier_without_round_records(root: Path) -> None:
    other = root.parent / "another" / root.name
    (other / "src").mkdir(parents=True)
    (other / "src" / "a.py").write_text("value = 1\n", encoding="utf-8")
    _ran_micro(other, "foreign")
    _restamp(
        other,
        "foreign",
        pipeline.EstimateStamp(0.001, ESTIMATE_COUNTING_VERSION, "claude"),
        extra_cost=Measured(1.0),
    )

    result = _expectation(root)
    assert result.multiplier == DEFAULT_VERIFIER_MULTIPLIER
    assert result.source is VerifierMultiplierSource.DEFAULT


def test_run_group_stamps_the_expectation_of_the_plan_it_was_given(root: Path) -> None:
    review = create_feature_review(root, ["src"], name="given")
    settings = settings_for(MicroFake({1: []}))
    assembly = AssemblyInput.load(review)
    given = GroupExpectation(0.123, 2.0, VerifierMultiplierSource.RUN_RECORDS)
    plan = replace(plan_of(assembly, MICRO, settings, NO_MCP), expectation=given)

    run_group(assembly, settings, plan=plan)

    stored = pipeline.read_runs(review.id.directory())[MICRO]
    assert stored.estimate_stamp == pipeline.EstimateStamp(
        0.123, ESTIMATE_COUNTING_VERSION, "claude"
    )

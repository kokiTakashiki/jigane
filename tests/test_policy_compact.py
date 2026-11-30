from pathlib import Path

import pytest
from fakes import MacroFake, settings_for
from review_fakes import make_review
from test_policy_classes import whole
from test_policy_field_copies import _range_review
from test_policy_principle_shapes import ABSTRACT_ONE

from jigane.judgment_map.kinds import Kind
from jigane.judgment_map.region_table import CodeRegion
from jigane.languages.base import Span
from jigane.llm_runs.adapter import adapter_for
from jigane.reviews.lifecycle import Review
from jigane.skills.assembly import AssemblyInput
from jigane.skills.macro_principles_run import run_policy
from jigane.storage.agent_selection import Agent
from jigane.storage.store import ReviewKind


def _macro_calls(review: Review, agent: Agent) -> MacroFake:
    review.id.directory().mkdir(parents=True)
    fake = MacroFake([])
    adapter = adapter_for(agent, invoke_override=fake)
    assembly = AssemblyInput.load(review)
    settings = settings_for(adapter.invoke)
    run_policy(assembly, settings, assigned_principles=adapter.principle_numbers())
    return fake


@pytest.mark.parametrize("agent", list(Agent))
def test_diagram_keeps_moved_path_and_region_locations(tmp_path: Path, agent: Agent) -> None:
    directory = "src/deeply_nested_folder_for_materials/subfolder_with_escaped_names"
    paths = [f"{directory}/part_{i:03d} 資料%A.py" for i in range(100)]
    moved, *others = paths
    old = "old.py"
    test = "tests/test_call.py"
    paths.append(test)
    regions = [
        CodeRegion(
            kind=Kind.PUBLIC_INTERFACE,
            id=f"J{number}",
            path=moved,
            qualified_name=f"Owner.{name}",
            key=f"{moved}::Owner.{name}::public_interface" if number != 2 else "legacy-key",
            summary="",
            old_span=Span(number, number),
            new_span=None if number == 2 else Span(number, number),
            old_path=old,
            line_count=1,
            content_hash="",
        ).to_stored_dict()
        for number, name in enumerate(("first", "second", "third"), 1)
    ]
    regions.append({**regions[0], "id": "J4", "path": test, "old_path": None})
    review = make_review(
        tmp_path,
        paths,
        kind=ReviewKind.FEATURE,
        judgment_map={
            "segments": [
                {**whole(moved, 3), "old_path": old},
                *(whole(path, 3) for path in others),
            ],
            "regions": regions,
            "line_counts": {},
        },
    )
    prompt = _macro_calls(review, agent).prompt
    assert "移動元: old.py" in prompt
    rows = {line.split()[1]: line for line in prompt.splitlines() if line.startswith("| J")}
    assert f"| {moved} | Owner.first |  | 1-1 |" in rows["J1"]
    assert f"| {moved} | Owner.second |  | 2-2（変更前） |" in rows["J2"]
    assert "| legacy-key |" in rows["J2"]
    assert f"| {moved} | Owner.third |  | 3-3 |" in rows["J3"]
    assert f"| {test} | Owner.first |  | 1-1 |" in rows["J4"]


@pytest.mark.parametrize("agent", list(Agent))
def test_principle_launches_keep_type_edges_and_declaration_changes(
    tmp_path: Path, agent: Agent
) -> None:
    before = ABSTRACT_ONE.replace("class One(Base):\n", "class One(Base):\n    value: int\n")
    before += "\n\ndef send(to: int, msg: str, old: bool):\n    pass\n"
    after = before.replace("value: int", "value: str")
    after = after.replace("to: int", "to: float").replace("old: bool", "new: str")
    review = _range_review(tmp_path, {"m.py": before}, {"m.py": after})
    calls = {call.principle: call.prompt for call in _macro_calls(review, agent).principle_calls}
    assert "Base <|-- One" in calls["P2"]
    assert "%% Base m.py:4" in calls["P2"]
    assert "%% One m.py:9" in calls["P2"]
    p3 = calls["P3"]
    assert "One.value: str（前: value: int）" in p3
    assert "m.send(to: float, msg: str, new: str)（前: send(to: int, msg: str, old: bool)）" in p3

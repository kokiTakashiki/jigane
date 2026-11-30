"""図と設計書の macro のパリティ。"""

import pytest
from agent_parity_fixtures import AgentPlan, plans
from test_prompt_key_sentences import key_sentences

from jigane.llm_runs.launch_failure import StoredInvocation
from jigane.skills import macro, macro_design, macro_shared

__all__ = ["plans"]


@pytest.mark.parametrize("plans", ["diagram", "design"], indirect=True)
def test_macro_main_body(plans: tuple[AgentPlan, AgentPlan]) -> None:
    claude, codex = plans
    assert claude.bodies[0] == codex.bodies[0]


@pytest.mark.parametrize("plans", ["diagram"], indirect=True)
def test_macro_principle_bodies(plans: tuple[AgentPlan, AgentPlan]) -> None:
    claude, codex = (
        {call.principle: call.prompt for call in plan.calls if call.principle} for plan in plans
    )
    if not codex:
        pytest.fail("共通の原則の起動がありません")
    assert codex == {number: body for number, body in claude.items() if number != "P4"}


@pytest.mark.parametrize(
    ("plans", "has_p4"), [("diagram", True), ("design", False)], indirect=["plans"]
)
def test_macro_roles(plans: tuple[AgentPlan, AgentPlan], *, has_p4: bool) -> None:
    claude, codex = plans
    assert (("principle", "P4") in claude.roles) is has_p4
    assert codex.roles == tuple(role for role in claude.roles if role[1] != "P4")


@pytest.mark.parametrize("plans", ["diagram", "design"], indirect=True)
def test_macro_materials(plans: tuple[AgentPlan, AgentPlan]) -> None:
    claude, codex = (
        {line for line in plan.bodies[0].splitlines() if line.startswith(("### ", "#### "))}
        for plan in plans
    )
    assert claude == codex


@pytest.mark.parametrize("plans", ["diagram", "design"], indirect=True)
def test_macro_run_stamps_the_templates_it_uses(plans: tuple[AgentPlan, AgentPlan]) -> None:
    sentences = key_sentences()
    for plan in plans:
        rows = [StoredInvocation.from_json(row) for row in plan.result["run"]["invocations"]]
        assert len(rows) == len(plan.calls)
        for call in plan.calls:
            [row] = [
                row
                for row in rows
                if (row.role, row.viewpoint) == (call.policy_role, call.principle)
            ]
            if call.principle is not None:
                name = "macro_principles"
                stamp = macro_shared.stamp_template(name, call.prompt)
            elif call.policy_role == "design":
                name = "macro_design"
                stamp = macro_design.stamp_design_prompt(call.prompt)
            else:
                assert call.policy_role == "diagram"
                name = "macro_diagram"
                stamp = macro.stamp_diagram_prompt(call.prompt)
            assert all(call.prompt.count(sentence) == 1 for sentence in sentences[name])
            assert row.stamp == stamp
            assert stamp.chars == len(call.prompt)


@pytest.mark.parametrize("plans", ["diagram", "design"], indirect=True)
def test_macro_run_keeps_evidence_from_the_normal_materials(
    plans: tuple[AgentPlan, AgentPlan],
) -> None:
    for plan in plans:
        main = plan.calls[0]
        findings = {
            finding["viewpoint"]: finding["evidence"] for finding in plan.result["findings"]
        }
        if main.policy_role == "design":
            assert "5  `sample` は項目を返す。" in main.prompt
            assert findings == {"M2": [{"path": "design.md", "start_line": 5, "end_line": 5}]}
        else:
            assert "sample.py:1" in main.prompt
            [p1] = [call.prompt for call in plan.calls if call.principle == "P1"]
            assert "sample.py:4" in p1
            assert "use.py:2" in p1
            assert findings == {
                "M2": [{"path": "sample.py", "start_line": 1, "end_line": 1}],
                "P1": [
                    {"path": "sample.py", "start_line": 4, "end_line": 4},
                    {"path": "use.py", "start_line": 2, "end_line": 2},
                ],
            }

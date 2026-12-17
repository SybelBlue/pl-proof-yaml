import sys
from pathlib import Path
from types import SimpleNamespace

import lxml.html
import pytest
from prairielearn.internal import question_phases

import pl_proof_yaml

from .helpers import MODULE_PATH


def test_controller_test_hook_is_discoverable(monkeypatch: pytest.MonkeyPatch) -> None:
    def generate_submission(_element_html, data):
        data["raw_submitted_answers"]["proof-input"] = "[]"

    monkeypatch.setattr(pl_proof_yaml, "test", generate_submission)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.chdir(Path.cwd())
    data = {"options": {}, "raw_submitted_answers": {}}
    question_phases.process(
        "test",
        data,
        {
            "html": '<pl-proof-yaml answers-name="proof" />',
            "course_path": str(MODULE_PATH.parents[3]),
            "elements": {
                "pl-proof-yaml": {
                    "name": "pl-proof-yaml",
                    "type": "course",
                    "controller": "pl-proof-yaml.py",
                }
            },
            "element_extensions": {},
        },
    )
    assert data["raw_submitted_answers"] == {"proof-input": "[]"}


@pytest.mark.parametrize(
    ("grade_as_one", "dropdown_correct", "expected_score"),
    [(False, False, 0.5), (True, False, 0), (True, True, 0.5)],
)
def test_grading_uses_only_submitted_proof_dropdowns_in_whole_proof_mode(
    monkeypatch: pytest.MonkeyPatch,
    grade_as_one: bool,
    dropdown_correct: bool,
    expected_score: float,
) -> None:
    selected = pl_proof_yaml.BlankDropdown("proof-line-2-BLANK", "selected", 5, ())
    omitted = pl_proof_yaml.BlankDropdown(
        "proof-distractor-global-1-BLANK", "omitted", 5, ()
    )
    monkeypatch.setattr(
        pl_proof_yaml,
        "_build_parts",
        lambda _element, _data: ("<pl-order-blocks />", [selected, omitted], None),
    )

    def grade_ordering(_html, data):
        data["partial_scores"]["proof"] = {"score": 0.5, "weight": 5}

    def grade_dropdown(html, data):
        name = lxml.html.fragment_fromstring(html).get("answers-name")
        data["partial_scores"][name] = {
            "score": int(name == selected.answers_name and dropdown_correct),
            "weight": 1,
            "feedback": "Dropdown feedback",
        }

    controllers = {
        "pl-order-blocks": SimpleNamespace(grade=grade_ordering),
        "pl-multiple-choice": SimpleNamespace(grade=grade_dropdown),
    }
    monkeypatch.setattr(
        pl_proof_yaml, "_load_element_controller", controllers.__getitem__
    )
    unrelated = {"score": 0, "weight": 2}
    data = {
        "partial_scores": {
            "proof-comment": unrelated.copy(),
            omitted.answers_name: {"score": 0, "weight": 1},
        },
        "submitted_answers": {
            "proof": [{"inner_html": pl_proof_yaml._render_multiple_choice(selected)}]
        },
    }

    pl_proof_yaml.grade(
        f'<pl-proof-yaml answers-name="proof" grade-as-one="{str(grade_as_one).lower()}" />',
        data,
    )

    scores = data["partial_scores"]
    assert scores["proof"] == {"score": expected_score, "weight": 5}
    assert scores["proof-comment"] == unrelated
    assert scores[selected.answers_name]["weight"] == (0 if grade_as_one else 1)
    assert scores[selected.answers_name]["feedback"] == "Dropdown feedback"
    assert (omitted.answers_name in scores) is not grade_as_one

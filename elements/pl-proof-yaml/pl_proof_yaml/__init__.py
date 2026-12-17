from __future__ import annotations

import importlib.util
import json
import re
import reprlib
import sys
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import chevron
import lxml.html
import prairielearn as pl
from prairielearn.internal import question_phases as pl_question_phases

PACKAGE_DIR = Path(__file__).resolve().parent

DEBUG_PROOF_YAML: ContextVar[bool] = ContextVar("DEBUG_PROOF_YAML", default=True)


@contextmanager
def debugging_mode(debug=True):
    id = DEBUG_PROOF_YAML.set(debug)
    try:
        yield id
    finally:
        DEBUG_PROOF_YAML.reset(id)


def _debug(message: str) -> None:
    if DEBUG_PROOF_YAML.get(False):
        print(f"[pl-proof-yaml] {message}", file=sys.stderr, flush=True)


def _with_debug_logging[**P, R](f: Callable[P, R]) -> Callable[P, R]:
    """Call `_debug` when the wrapped function starts and finishes."""

    @wraps(f)
    def inner(*args: P.args, **kwargs: P.kwargs) -> R:
        _debug(
            f"{f.__name__} called: "
            f"args={reprlib.repr(args)}, kwargs={reprlib.repr(kwargs)}"
        )
        try:
            out = f(*args, **kwargs)
        except:
            _debug(f"{f.__name__} erred!")
            raise

        _debug(f"{f.__name__} completed: retvalue={reprlib.repr(out)}")
        return out

    return inner


@_with_debug_logging
def _find_course_dir(path: Path) -> Path:
    for candidate in (path, *path.parents):
        if (candidate / "infoCourse.json").exists():
            return candidate
    return path.parents[2]


COURSE_DIR = _find_course_dir(PACKAGE_DIR)

_debug(f"module import: package_dir={PACKAGE_DIR}, course_dir={COURSE_DIR}")

from .proof_yaml_parser import Blank, Distractor, Proof, loads
from .proof_yaml_parser.parameters import PARAMETER_REFERENCE, literal_spans

TEMPLATE_FILE = PACKAGE_DIR / "pl-proof-yaml.mustache"
_RAW_HTML_ELEMENTS = frozenset(
    {"iframe", "noembed", "noframes", "noscript", "plaintext", "script", "style", "xmp"}
)
_ELEMENT_CONTROLLERS: dict[str, ModuleType] = {}

REQUIRED_ATTRIBS = ("answers-name",)
OPTIONAL_ATTRIBS = (
    "directory",
    "proof-file",
    "proof-dir",
    "proof-index",
    "grade-as-one",
    "grading-method",
    "source-blocks-order",
    "partial-credit",
    "feedback",
    "source-header",
    "solution-header",
    "solution-placement",
    "weight",
    "inline",
    "display-blocks",
    "allow-blank",
    "include-distractors",
    "hide-problem-statement",
)

DIRECTORY_OPTIONS = (
    "clientFilesCourse",
    "clientFilesQuestion",
    "question",
    "serverFilesCourse",
)


@dataclass(frozen=True)
class Block:
    parts: tuple[dict[str, Any], ...]
    correct: bool
    tag: str
    depends: str
    distractor_for: str | None = None


@dataclass(frozen=True)
class BlankDropdown:
    answers_name: str
    label: str
    width_ch: int
    choices: tuple[dict[str, str], ...]
    allow_blank: bool = False


def _get_string_attrib(
    element: Any, name: str, default: str | None = None
) -> str | None:
    value = pl.get_string_attrib(element, name, default)
    if isinstance(value, str):
        value = value.strip()
    return value or default


def _resolve_file(raw_path: str, directory: str, data: dict[str, Any]) -> Path:
    options = data["options"]
    if directory == "serverFilesCourse":
        root = Path(options["server_files_course_path"]).resolve()
    elif directory == "clientFilesCourse":
        root = Path(options["client_files_course_path"]).resolve()
    elif directory == "clientFilesQuestion":
        root = Path(
            options.get(
                "client_files_question_path",
                Path(options["question_path"]) / "clientFilesQuestion",
            )
        ).resolve()
    elif directory == "question":
        root = Path(options["question_path"]).resolve()
    else:
        choices = ", ".join(sorted(DIRECTORY_OPTIONS))
        raise ValueError(f"Attribute 'directory' must be one of: {choices}.")

    path = (root / raw_path).resolve()
    if root not in path.parents and path != root:
        raise ValueError(f"Path {raw_path!r} must stay inside {directory}.")
    _debug(f"resolved {directory}:{raw_path} -> {path} exists={path.exists()}")
    return path


def _load_proofs(element: Any, data: dict[str, Any]) -> list[Proof]:
    directory = cast(str, _get_string_attrib(element, "directory", "serverFilesCourse"))
    proof_file = _get_string_attrib(element, "proof-file")
    proof_dir = _get_string_attrib(element, "proof-dir")
    _debug(
        "load request: "
        f"directory={directory!r}, proof_file={proof_file!r}, proof_dir={proof_dir!r}"
    )

    if proof_file and proof_dir:
        raise ValueError("Use either 'proof-file' or 'proof-dir', not both.")
    if proof_file:
        return loads(_resolve_file(proof_file, directory, data))
    if proof_dir:
        return loads(_resolve_file(proof_dir, directory, data))

    raise ValueError("pl-proof-yaml requires either 'proof-file' or 'proof-dir'.")


def _parameter_text(path: str, params: dict[str, Any], field: str) -> str:
    value: Any = params
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            raise ValueError(f"Unknown proof parameter 'params.{path}' in {field}.")
        value = value[key]
    if not isinstance(value, (str, int, float, bool)):
        raise ValueError(f"Proof parameter 'params.{path}' in {field} must be a scalar.")
    return str(value)


def _interpolate_params(
    text: str,
    params: dict[str, Any] | None,
    field: str,
    start: int = 0,
    end: int | None = None,
) -> str:
    if params is None:
        return text[start:end]

    parts: list[str] = []
    # Match against the full source so a blank boundary cannot change which braces match.
    for match in PARAMETER_REFERENCE.finditer(text, start):
        if end is not None and match.end() > end:
            break
        parts.append(text[start : match.start()])
        parts.append(_parameter_text(match[1], params, field))
        start = match.end()
    parts.append(text[start:end])
    return "".join(parts)


def _interpolate_problem(problem: str, params: dict[str, Any]) -> str:
    if not PARAMETER_REFERENCE.search(problem):
        return problem

    fragment = lxml.html.fragment_fromstring(problem, create_parent=True)

    def interpolate_text(node: lxml.html.HtmlElement) -> None:
        if not isinstance(node.tag, str) or node.tag in _RAW_HTML_ELEMENTS:
            return
        if node.text:
            node.text = _interpolate_params(node.text, params, "problem statement")
        for child in node:
            interpolate_text(child)
            if child.tail:
                child.tail = _interpolate_params(child.tail, params, "problem statement")

    interpolate_text(fragment)
    return pl.inner_html(fragment)


def _line_parts_with_dropdowns(
    step: str,
    blanks: tuple[Blank, ...],
    dropdowns: list[BlankDropdown],
    *,
    params: dict[str, Any] | None,
    tag: str,
) -> tuple[dict[str, Any], ...]:
    parts: list[dict[str, Any]] = []
    field = f"{tag} step"
    spans = (
        tuple(literal_spans(step, interpolate_params=params is not None))
        if blanks
        else ()
    )
    start = 0

    def find_marker(marker: str) -> int:
        for left, right in spans:
            if (index := step.find(marker, max(start, left), right)) != -1:
                return index
        return -1

    for blank, dropdown in zip(blanks, dropdowns, strict=True):
        marker = str(blank.id)
        index = find_marker(marker)
        if index == -1:
            marker = "BLANK"
            index = find_marker(marker)
        if index == -1:
            parts.append({"text": _interpolate_params(step, params, field, start)})
            start = len(step)
        else:
            parts.append({"text": _interpolate_params(step, params, field, start, index)})
            parts.append({"dropdown": _dropdown_context(dropdown)})
            start = index + len(marker)
    if start < len(step):
        parts.append({"text": _interpolate_params(step, params, field, start)})
    return tuple(parts)


def _line_tag(line_id: object) -> str:
    return "line-" + re.sub(r"[^A-Za-z0-9_-]", "-", str(line_id)).strip("-")


def _blank_answers_name(answers_name: str, line_tag: str, blank: Blank) -> str:
    blank_tag = re.sub(r"[^A-Za-z0-9_-]", "-", str(blank.id)).strip("-")
    return f"{answers_name}-{line_tag}-{blank_tag}"


def _dedupe_choices(
    blank: Blank, params: dict[str, Any] | None, label: str
) -> tuple[dict[str, str], ...]:
    choices: list[dict[str, str]] = []
    seen: set[str] = set()
    for value, correct in (
        (blank.correct, True),
        *((x, False) for x in blank.incorrect),
    ):
        field = f"{label} {'correct' if correct else 'incorrect'} choice"
        text = _interpolate_params(value, params, field)
        # Multiple choice treats surrounding whitespace as insignificant.
        key = text.strip() if params is not None else text
        if key in seen:
            continue
        seen.add(key)
        choices.append({"text": text, "correct": "true" if correct else "false"})
    return tuple(choices)


def _dropdown_context(dropdown: BlankDropdown) -> dict[str, Any]:
    return {
        "answers_name": dropdown.answers_name,
        "label": dropdown.label,
        "width_ch": dropdown.width_ch,
        "choices": list(dropdown.choices),
        "allow_blank": dropdown.allow_blank,
    }


def _dropdown_width_ch(choices: tuple[dict[str, str], ...]) -> int:
    return max((len(choice["text"]) for choice in choices), default=12)


def _make_blocks_and_dropdowns(
    theorem: Proof, answers_name: str, params: dict[str, Any] | None = None
) -> tuple[list[Block], list[BlankDropdown]]:
    tags_by_id = {line.id: _line_tag(line.id) for line in theorem.lines}
    blocks: list[Block] = []
    dropdowns: list[BlankDropdown] = []
    has_unpaired_distractors = bool(theorem.distractors)

    def make_dropdowns(
        blanks: tuple[Blank, ...], tag: str, *, allow_blank: bool
    ) -> list[BlankDropdown]:
        result: list[BlankDropdown] = []
        for blank in blanks:
            label = f"{tag}:{blank.id}"
            choices = _dedupe_choices(blank, params, label)
            result.append(
                BlankDropdown(
                    answers_name=_blank_answers_name(answers_name, tag, blank),
                    label=label,
                    width_ch=_dropdown_width_ch(choices),
                    choices=choices,
                    allow_blank=allow_blank,
                )
            )
        dropdowns.extend(result)
        return result

    def append_distractor(
        distractor: Distractor,
        tag: str,
        distractor_for: str | None = None,
        *,
        allow_blank: bool = False,
    ) -> None:
        distractor_dropdowns = make_dropdowns(
            distractor.blanks, tag, allow_blank=allow_blank
        )
        blocks.append(
            Block(
                parts=_line_parts_with_dropdowns(
                    distractor.step,
                    distractor.blanks,
                    distractor_dropdowns,
                    params=params,
                    tag=tag,
                ),
                correct=False,
                tag=tag,
                depends="",
                distractor_for=distractor_for,
            )
        )

    for line in theorem.lines:
        line_tag = tags_by_id[line.id]
        group_allows_blank = has_unpaired_distractors or bool(line.distractors)
        line_dropdowns = make_dropdowns(
            line.blanks, line_tag, allow_blank=group_allows_blank
        )
        blocks.append(
            Block(
                parts=_line_parts_with_dropdowns(
                    line.step, line.blanks, line_dropdowns, params=params, tag=line_tag
                ),
                correct=True,
                tag=line_tag,
                depends="|".join(
                    ",".join(
                        tags_by_id[dependency]
                        for dependency in alternative
                        if dependency in tags_by_id
                    )
                    for alternative in (
                        line.depends_any_of if line.depends_any_of else (line.depends,)
                    )
                ),
            )
        )

        for index, distractor in enumerate(line.distractors, start=1):
            append_distractor(
                distractor,
                f"distractor-{line_tag}-{index}",
                distractor_for=line_tag,
                allow_blank=group_allows_blank,
            )

    for index, distractor in enumerate(theorem.distractors, start=1):
        append_distractor(
            distractor,
            f"distractor-global-{index}",
            allow_blank=True,
        )

    return blocks, dropdowns


def _render_template(template_file: Path, context: dict[str, Any]) -> str:
    with template_file.open(encoding="utf-8") as template:
        return chevron.render(
            template,
            context,
            partials_path=str(template_file.parent),
        )


def _render_order_blocks(html_params: dict[str, Any]) -> str:
    return _render_template(TEMPLATE_FILE, html_params)


def _render_multiple_choice(dropdown: BlankDropdown) -> str:
    return _render_template(
        PACKAGE_DIR / "pl-proof-yaml-multiple-choice.mustache",
        _dropdown_context(dropdown),
    )


def _selected_dropdown_answer_names(
    selected_blocks: object, dropdowns: list[BlankDropdown]
) -> set[str]:
    if not dropdowns or not isinstance(selected_blocks, list):
        return set()

    known_names = {dropdown.answers_name for dropdown in dropdowns}
    selected_names: set[str] = set()
    for block in selected_blocks:
        if not isinstance(block, dict) or not isinstance(
            inner_html := block.get("inner_html"), str
        ):
            continue

        fragment = lxml.html.fragment_fromstring(inner_html, create_parent=True)
        selected_names.update(
            name
            for dropdown in fragment.xpath(".//pl-multiple-choice")
            if (name := dropdown.get("answers-name")) in known_names
        )

    return selected_names


def _validate_selected_dropdowns(
    answers_name: str, selected_names: set[str], data: dict[str, Any]
) -> None:
    if answers_name in data["format_errors"]:
        return

    if any(not data["submitted_answers"].get(name) for name in selected_names):
        data["format_errors"][answers_name] = (
            "All selection boxes in the submitted blocks must have an answer."
        )


def _whole_proof_dropdown_names(
    element: lxml.html.HtmlElement,
    answers_name: str,
    selected_blocks: list[dict[str, Any]],
    dropdowns: list[BlankDropdown],
    data: dict[str, Any],
) -> set[str]:
    if _get_string_attrib(element, "grading-method") == "unordered":
        # The unordered grader identifies blocks by UUID, so use the prepared HTML.
        selected_uuids = {block["uuid"] for block in selected_blocks}
        selected_blocks = [
            block
            for block in data["params"][answers_name]
            if block["uuid"] in selected_uuids
        ]
    return _selected_dropdown_answer_names(selected_blocks, dropdowns)


def _find_element_controller(element_name: str) -> Path:
    controller_name = f"{element_name}.py"
    candidates = [
        Path(pl_question_phases.CORE_ELEMENTS_PATH) / element_name / controller_name,
        Path.cwd() / "elements" / element_name / controller_name,
        Path.cwd()
        / "apps"
        / "prairielearn"
        / "elements"
        / element_name
        / controller_name,
    ]
    for parent in Path.cwd().parents:
        candidates.extend(
            [
                parent / "elements" / element_name / controller_name,
                parent
                / "apps"
                / "prairielearn"
                / "elements"
                / element_name
                / controller_name,
            ]
        )
    pl_path = Path(getattr(pl, "__file__", "")).resolve()
    for parent in pl_path.parents:
        candidates.extend(
            [
                parent / "elements" / element_name / controller_name,
                parent
                / "apps"
                / "prairielearn"
                / "elements"
                / element_name
                / controller_name,
            ]
        )
    for candidate in candidates:
        if candidate.exists():
            return candidate.resolve()
    raise FileNotFoundError(f"Could not locate PrairieLearn's {controller_name}")


def _load_element_controller(element_name: str) -> ModuleType:
    if element_name in _ELEMENT_CONTROLLERS:
        return _ELEMENT_CONTROLLERS[element_name]

    controller_path = _find_element_controller(element_name)
    controller_dir = controller_path.parent
    if str(controller_dir) not in sys.path:
        sys.path.insert(0, str(controller_dir))

    if element_name == "pl-order-blocks":
        try:
            module = pl.load_host_script("pl-order-blocks.py")
        except ImportError:
            module = None
        if module is not None:
            _ELEMENT_CONTROLLERS[element_name] = module
            _debug(f"loaded {element_name} host script from {controller_path}")
            return module

    module_name = f"_pl_proof_yaml_{element_name.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(module_name, controller_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {controller_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    _ELEMENT_CONTROLLERS[element_name] = module
    _debug(f"loaded {element_name} controller from {controller_path}")
    return module


@_with_debug_logging
def _build_parts(
    element: lxml.html.HtmlElement, data: dict[str, Any]
) -> tuple[str, list[BlankDropdown], str | None]:
    pl.check_attribs(element, list(REQUIRED_ATTRIBS), list(OPTIONAL_ATTRIBS))
    _debug(f"attributes after parse: {dict(element.attrib)}")

    proof_index = pl.get_integer_attrib(element, "proof-index", 0)
    proofs = _load_proofs(element, data)
    _debug(f"loaded {len(proofs)} proof(s), requested proof_index={proof_index}")
    if proof_index < 0 or proof_index >= len(proofs):
        raise ValueError(
            f"proof-index {proof_index} is out of range for {len(proofs)} proof(s)."
        )

    answers_name = cast(str, _get_string_attrib(element, "answers-name"))
    theorem = proofs[proof_index]
    params = data.get("params", {}) if theorem.interpolate_params else None
    blocks, dropdowns = _make_blocks_and_dropdowns(theorem, answers_name, params)
    correct_count = sum(1 for block in blocks if block.correct)
    _debug(
        f"selected proof problem={theorem.problem!r}; "
        f"blocks={len(blocks)}, correct={correct_count}, "
        f"dropdowns={len(dropdowns)}"
    )

    grading_method = _get_string_attrib(element, "grading-method", "dag")
    emit_dag_attrs = grading_method == "dag"

    html_params = {
        "answers_name": answers_name,
        "grading_method": grading_method,
        "source_blocks_order": _get_string_attrib(
            element, "source-blocks-order", "random-sections"
        ),
        "distractor_order": None,
        "partial_credit": _get_string_attrib(element, "partial-credit"),
        "feedback": _get_string_attrib(element, "feedback"),
        "source_header": _get_string_attrib(element, "source-header"),
        "solution_header": _get_string_attrib(element, "solution-header"),
        "solution_placement": _get_string_attrib(element, "solution-placement"),
        "max_incorrect": None,
        "min_incorrect": None,
        "weight": _get_string_attrib(element, "weight"),
        "inline": _get_string_attrib(element, "inline"),
        "display_blocks": _get_string_attrib(element, "display-blocks"),
        "allow_blank": _get_string_attrib(element, "allow-blank"),
        "blocks": [
            {
                "parts": list(block.parts),
                "correct": "true" if block.correct else "false",
                "tag": block.tag,
                "depends": block.depends,
                "has_depends": bool(block.depends),
                "distractor_for": block.distractor_for,
                "emit_dag_attrs": emit_dag_attrs,
            }
            for block in blocks
        ],
    }
    order_blocks_html = _render_order_blocks(html_params)
    _debug(
        f"rendered pl-order-blocks html length={len(order_blocks_html)}; "
        f"multiple_choice_count={len(dropdowns)}"
    )
    problem_statement = (
        None
        if pl.get_boolean_attrib(element, "hide-problem-statement", False)
        else theorem.problem
    )
    if problem_statement is not None and params is not None:
        problem_statement = _interpolate_problem(problem_statement, params)
    return order_blocks_html, dropdowns, problem_statement


@_with_debug_logging
def render(element_html: str | bytes, data: dict[str, Any]) -> str:
    element = lxml.html.fragment_fromstring(element_html)
    order_blocks_html, _dropdowns, problem_statement = _build_parts(element, data)
    if problem_statement is None:
        return order_blocks_html
    return _render_template(
        PACKAGE_DIR / "pl-proof-yaml-problem.mustache",
        {
            "problem_statement": problem_statement,
            "order_blocks_html": order_blocks_html,
        },
    )


@_with_debug_logging
def prepare(element_html: str | bytes, data: dict[str, Any]) -> None:
    element = lxml.html.fragment_fromstring(element_html)
    pl.get_boolean_attrib(element, "grade-as-one", False)
    order_blocks_html, dropdowns, _problem_statement = _build_parts(element, data)
    _load_element_controller("pl-order-blocks").prepare(order_blocks_html, data)
    multiple_choice = _load_element_controller("pl-multiple-choice")
    for dropdown in dropdowns:
        multiple_choice.prepare(_render_multiple_choice(dropdown), data)


@_with_debug_logging
def parse(element_html: str | bytes, data: dict[str, Any]) -> None:
    element = lxml.html.fragment_fromstring(element_html)
    answers_name = cast(str, _get_string_attrib(element, "answers-name"))
    grade_as_one = pl.get_boolean_attrib(element, "grade-as-one", False)
    order_blocks_html, dropdowns, _problem_statement = _build_parts(element, data)
    _load_element_controller("pl-order-blocks").parse(order_blocks_html, data)

    if grade_as_one and answers_name in data["format_errors"]:
        return
    selected_blocks = data["submitted_answers"].get(answers_name, [])
    selected_names: set[str] = set()
    if grade_as_one:
        selected_names = _whole_proof_dropdown_names(
            element, answers_name, selected_blocks, dropdowns, data
        )
    elif answers_name not in data["format_errors"]:
        selected_names = _selected_dropdown_answer_names(selected_blocks, dropdowns)

    multiple_choice = _load_element_controller("pl-multiple-choice")
    for dropdown in dropdowns:
        if not grade_as_one or dropdown.answers_name in selected_names:
            multiple_choice.parse(_render_multiple_choice(dropdown), data)

    _validate_selected_dropdowns(answers_name, selected_names, data)


@_with_debug_logging
def grade(element_html: str | bytes, data: dict[str, Any]) -> None:
    element = lxml.html.fragment_fromstring(element_html)
    order_blocks_html, dropdowns, _problem_statement = _build_parts(element, data)
    _load_element_controller("pl-order-blocks").grade(order_blocks_html, data)
    multiple_choice = _load_element_controller("pl-multiple-choice")

    if not pl.get_boolean_attrib(element, "grade-as-one", False):
        for dropdown in dropdowns:
            multiple_choice.grade(_render_multiple_choice(dropdown), data)
        return

    answers_name = cast(str, _get_string_attrib(element, "answers-name"))
    selected_names = _whole_proof_dropdown_names(
        element, answers_name, data["submitted_answers"][answers_name], dropdowns, data
    )
    scores = data["partial_scores"]
    for dropdown in dropdowns:
        name = dropdown.answers_name
        if name not in selected_names:
            scores.pop(name, None)
            continue
        multiple_choice.grade(_render_multiple_choice(dropdown), data)
        scores[name]["weight"] = 0
        if scores[name]["score"] != 1:
            scores[answers_name]["score"] = 0


@_with_debug_logging
def test(element_html: str | bytes, data: dict[str, Any]) -> None:
    element = lxml.html.fragment_fromstring(element_html)
    order_blocks_html, dropdowns, _problem_statement = _build_parts(element, data)
    _load_element_controller("pl-order-blocks").test(order_blocks_html, data)
    multiple_choice = _load_element_controller("pl-multiple-choice")

    if not pl.get_boolean_attrib(element, "grade-as-one", False):
        for dropdown in dropdowns:
            multiple_choice.test(_render_multiple_choice(dropdown), data)
        return

    answers_name = cast(str, _get_string_attrib(element, "answers-name"))
    raw_name = f"{answers_name}-input"
    if data["test_type"] == "invalid":
        # An empty list is valid when allow-blank is enabled.
        data["raw_submitted_answers"][raw_name] = "null"
        return

    selected_blocks = json.loads(data["raw_submitted_answers"][raw_name])
    if not selected_blocks and not pl.get_boolean_attrib(element, "allow-blank", False):
        # The ordering controller's incorrect test removes the first block.
        data["format_errors"][answers_name] = "No proof blocks were submitted."
        data["partial_scores"].pop(answers_name, None)
        return

    selected_names = _whole_proof_dropdown_names(
        element, answers_name, selected_blocks, dropdowns, data
    )
    # Keep submitted dropdowns correct so the incorrect test exercises ordering.
    dropdown_test_data = {**data, "test_type": "correct"}
    for dropdown in dropdowns:
        name = dropdown.answers_name
        if name in selected_names:
            multiple_choice.test(_render_multiple_choice(dropdown), dropdown_test_data)
            data["partial_scores"][name]["weight"] = 0

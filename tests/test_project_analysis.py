import pytest

from orch.errors import InvalidAnalysisResponseError
from orch.project_analysis import ProjectAnalysis, parse_project_analysis


def _valid_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "purpose": "A CLI tool for orchestrating AI coding agents.",
        "project_type": "cli tool",
        "languages": ["Python"],
        "frameworks": [],
        "source_directories": ["src"],
        "test_directories": ["tests"],
        "entry_points": ["src/orch/cli.py"],
        "test_commands": ["python -m pytest"],
        "build_commands": [],
        "run_commands": ["python -m orch.cli"],
        "important_files": ["README.md"],
        "architectural_notes": [],
        "existing_instructions": [],
        "uncertainties": [],
        "questions": [],
        "confidence": "high",
        "warnings": [],
    }
    payload.update(overrides)
    return payload


def test_valid_payload_parses_to_project_analysis():
    analysis = parse_project_analysis(_valid_payload())
    assert isinstance(analysis, ProjectAnalysis)
    assert analysis.purpose == "A CLI tool for orchestrating AI coding agents."
    assert analysis.languages == ("Python",)
    assert analysis.test_commands == ("python -m pytest",)


def test_non_dict_top_level_is_invalid():
    with pytest.raises(InvalidAnalysisResponseError):
        parse_project_analysis(["not", "a", "dict"])


def test_non_dict_top_level_string_is_invalid():
    with pytest.raises(InvalidAnalysisResponseError):
        parse_project_analysis("just a string")


@pytest.mark.parametrize(
    "field",
    [
        "purpose",
        "project_type",
        "languages",
        "source_directories",
        "test_directories",
        "test_commands",
        "build_commands",
        "run_commands",
        "uncertainties",
        "questions",
    ],
)
def test_missing_required_field_is_invalid(field: str):
    payload = _valid_payload()
    del payload[field]
    with pytest.raises(InvalidAnalysisResponseError):
        parse_project_analysis(payload)


def test_empty_purpose_is_invalid():
    with pytest.raises(InvalidAnalysisResponseError):
        parse_project_analysis(_valid_payload(purpose="   "))


def test_wrong_type_for_string_field_is_invalid():
    with pytest.raises(InvalidAnalysisResponseError):
        parse_project_analysis(_valid_payload(purpose=123))


def test_wrong_type_for_string_list_field_is_invalid():
    with pytest.raises(InvalidAnalysisResponseError):
        parse_project_analysis(_valid_payload(languages="Python"))


def test_string_list_with_non_string_items_is_invalid():
    with pytest.raises(InvalidAnalysisResponseError):
        parse_project_analysis(_valid_payload(languages=["Python", 42]))


def test_missing_optional_fields_default_sensibly():
    payload = _valid_payload()
    del payload["frameworks"]
    del payload["confidence"]
    del payload["warnings"]
    analysis = parse_project_analysis(payload)
    assert analysis.frameworks == ()
    assert analysis.confidence == ""
    assert analysis.warnings == ()


def test_extra_unknown_fields_are_ignored_not_fatal():
    payload = _valid_payload()
    payload["totally_unexpected_field"] = "some value"
    analysis = parse_project_analysis(payload)
    assert analysis.purpose == payload["purpose"]


def test_to_dict_is_plain_json_friendly_structure():
    analysis = parse_project_analysis(_valid_payload())
    as_dict = analysis.to_dict()
    assert as_dict["purpose"] == analysis.purpose
    assert isinstance(as_dict["languages"], list)
    assert as_dict["languages"] == ["Python"]

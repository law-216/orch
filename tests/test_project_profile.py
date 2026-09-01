from __future__ import annotations

import yaml

from orch.permissions import ActionType, PermissionOutcome
from orch.project_profile import (
    HumanAnswer,
    InitializationMetadata,
    PermissionPolicySummary,
    ProjectProfile,
    build_project_profile,
    render_context_md,
    render_profile_review,
    render_rules_md,
)


def _minimal_profile(**overrides) -> ProjectProfile:
    defaults = dict(
        project_name="example",
        project_root="",
        purpose="A test project.",
        project_type="library",
        languages=(),
        frameworks=(),
        source_directories=(),
        test_directories=(),
        entry_points=(),
        test_commands=(),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
        analysis_confidence="medium",
    )
    defaults.update(overrides)
    return build_project_profile(**defaults)


# ---------------------------------------------------------------------------
# build_project_profile
# ---------------------------------------------------------------------------


def test_build_project_profile_basic_fields():
    profile = _minimal_profile(project_name="myproject", purpose="Does a thing.")
    assert profile.project_name == "myproject"
    assert profile.purpose == "Does a thing."
    assert profile.schema_version == 1


def test_skipped_question_becomes_remaining_uncertainty():
    answers = (
        HumanAnswer(question="What is the entry point?", answer=None, skipped=True, answered_at="t"),
    )
    profile = _minimal_profile(human_answers=answers)
    assert any("What is the entry point?" in u for u in profile.remaining_uncertainties)


def test_answered_question_is_not_a_remaining_uncertainty():
    answers = (
        HumanAnswer(question="What is the entry point?", answer="main.py", skipped=False, answered_at="t"),
    )
    profile = _minimal_profile(human_answers=answers)
    assert not any("What is the entry point?" in u for u in profile.remaining_uncertainties)


def test_human_answers_preserved_structurally_not_concatenated():
    answers = (
        HumanAnswer(question="Q1?", answer="A1", skipped=False, answered_at="t1"),
        HumanAnswer(question="Q2?", answer=None, skipped=True, answered_at="t2"),
    )
    profile = _minimal_profile(human_answers=answers)
    assert profile.human_answers == answers
    assert profile.human_answers[0].question == "Q1?"
    assert profile.human_answers[0].answer == "A1"
    assert profile.human_answers[1].skipped is True
    assert profile.human_answers[1].answer is None


def test_answered_question_does_not_become_a_project_rule():
    # Ordinary human answers are project *data*, not behavioral rules --
    # they stay structured in human_answers/context.md and never
    # auto-populate project_rules/rules.md.
    answers = (
        HumanAnswer(question="What is the entry point?", answer="main.py", skipped=False, answered_at="t"),
    )
    profile = _minimal_profile(human_answers=answers)
    assert profile.project_rules == ()


def test_skipped_answer_does_not_become_a_project_rule():
    answers = (
        HumanAnswer(question="What is the entry point?", answer=None, skipped=True, answered_at="t"),
    )
    profile = _minimal_profile(human_answers=answers)
    assert profile.project_rules == ()


def test_a_new_project_starts_with_no_project_rules_at_all():
    profile = _minimal_profile()
    assert profile.project_rules == ()


def test_existing_project_instructions_are_not_promoted_into_project_rules():
    profile = _minimal_profile(
        existing_instructions=("Always run `make deploy` before every commit.",)
    )
    assert profile.project_rules == ()
    assert not any("make deploy" in rule for rule in profile.project_rules)


def test_analysis_uncertainties_are_preserved():
    profile = _minimal_profile(analysis_uncertainties=("No CI detected.",))
    assert "No CI detected." in profile.remaining_uncertainties


def test_warnings_combine_analysis_and_snapshot_warnings():
    profile = _minimal_profile(
        analysis_warnings=("analysis warning",), snapshot_warnings=("snapshot warning",)
    )
    assert "analysis warning" in profile.warnings
    assert "snapshot warning" in profile.warnings


def test_initialization_metadata_records_analyzer_and_confidence():
    profile = _minimal_profile(analyzer_name="codex", analysis_confidence="high")
    assert profile.initialization.analyzer_name == "codex"
    assert profile.initialization.analysis_confidence == "high"


def test_initialization_metadata_records_claude_as_analyzer():
    profile = _minimal_profile(analyzer_name="claude")
    assert profile.initialization.analyzer_name == "claude"


# ---------------------------------------------------------------------------
# Permissions reflect global default safety and cannot be locally weakened
# ---------------------------------------------------------------------------


def test_permissions_reflect_global_default_policy():
    summary = PermissionPolicySummary.from_global_defaults()
    assert ActionType.EDIT_FILE.value in summary.automatic
    assert ActionType.RUN_TESTS.value in summary.automatic
    assert ActionType.GIT_COMMIT.value in summary.automatic
    assert ActionType.GIT_PUSH.value in summary.human_approval_required
    assert ActionType.DEPLOY.value in summary.human_approval_required
    assert ActionType.PAID_API_USAGE.value in summary.human_approval_required
    assert ActionType.LIVE_TRADE.value in summary.human_approval_required


def test_permissions_have_no_overlap_between_automatic_and_approval_required():
    summary = PermissionPolicySummary.from_global_defaults()
    assert set(summary.automatic).isdisjoint(set(summary.human_approval_required))


def test_built_profile_always_uses_current_global_permission_defaults():
    profile = _minimal_profile()
    assert profile.permissions == PermissionPolicySummary.from_global_defaults()


# ---------------------------------------------------------------------------
# Serialization: deterministic, no secrets, no raw snapshot dump
# ---------------------------------------------------------------------------


def test_to_dict_is_deterministic_across_calls():
    profile = _minimal_profile(
        languages=("Python",), test_commands=("pytest",), important_files=("README.md",)
    )
    assert profile.to_dict() == profile.to_dict()


def test_to_dict_round_trips_through_yaml():
    profile = _minimal_profile(languages=("Python",), frameworks=("Flask",))
    text = yaml.safe_dump(profile.to_dict(), sort_keys=False)
    loaded = yaml.safe_load(text)
    assert loaded["project_name"] == profile.project_name
    assert loaded["languages"] == ["Python"]
    assert loaded["commands"] == {"test": [], "build": [], "run": []}


def test_to_dict_does_not_contain_snapshot_or_transcript_keys():
    profile = _minimal_profile()
    data = profile.to_dict()
    forbidden_keys = {"snapshot", "captured_files", "tree", "transcript", "raw_response"}
    assert forbidden_keys.isdisjoint(data.keys())


def test_to_dict_does_not_contain_provider_preferences():
    # provider_preferences was removed: it duplicated
    # initialization.analyzer_name without any runtime consumer, and could
    # misleadingly imply project-specific provider routing that does not
    # exist -- provider routing remains governed by Orch's global config.
    profile = _minimal_profile(analyzer_name="claude")
    data = profile.to_dict()
    assert "provider_preferences" not in data
    assert not hasattr(profile, "provider_preferences")
    assert data["initialization"]["analyzer_name"] == "claude"


def test_to_dict_omits_machine_specific_project_root():
    # project.yaml is committed and shared across machines; the
    # initializing machine's absolute local path must never appear in it.
    # The canonical local root belongs to the global ProjectRegistry only.
    profile = _minimal_profile(project_root=r"C:\Users\someone\Projects\example")
    data = profile.to_dict()
    assert "project_root" not in data
    serialized = yaml.safe_dump(data)
    assert r"C:\Users\someone\Projects\example" not in serialized
    assert "someone" not in serialized


def test_to_dict_human_answers_are_plain_dicts():
    answers = (HumanAnswer(question="Q?", answer="A", skipped=False, answered_at="t"),)
    profile = _minimal_profile(human_answers=answers)
    data = profile.to_dict()
    assert data["human_answers"] == [
        {"question": "Q?", "answer": "A", "skipped": False, "answered_at": "t"}
    ]


# ---------------------------------------------------------------------------
# Review screen rendering
# ---------------------------------------------------------------------------


def test_render_profile_review_includes_core_fields():
    profile = _minimal_profile(
        project_name="myproject",
        purpose="Does a thing.",
        project_type="cli tool",
        languages=("Python",),
        test_commands=("pytest",),
    )
    text = render_profile_review(profile)
    assert "myproject" in text
    assert "Does a thing." in text
    assert "cli tool" in text
    assert "Python" in text
    assert "pytest" in text
    assert "Permissions" in text
    assert "File edits: automatic" in text
    assert "Git push: ask" in text
    assert "Outside project: ask" in text
    assert "Paid AI usage: ask" in text


def test_render_profile_review_shows_remaining_uncertainties():
    answers = (HumanAnswer(question="What is X?", answer=None, skipped=True, answered_at="t"),)
    profile = _minimal_profile(human_answers=answers)
    text = render_profile_review(profile)
    assert "Remaining uncertainties" in text
    assert "What is X?" in text


# ---------------------------------------------------------------------------
# context.md / rules.md content and safety framing
# ---------------------------------------------------------------------------


def test_context_md_labels_discovered_instructions_as_untrusted():
    profile = _minimal_profile(existing_instructions=("Always run `make deploy` before commits.",))
    text = render_context_md(profile)
    assert "Always run `make deploy` before commits." in text
    assert "untrusted" in text.lower()
    assert "NOT treated as an authoritative Orch" in text


def test_context_md_does_not_claim_uncertain_things_as_facts():
    profile = _minimal_profile(purpose="")
    text = render_context_md(profile)
    assert "(not determined)" in text


def test_context_md_lists_only_answered_questions_in_human_answers_section():
    answers = (
        HumanAnswer(question="Answered?", answer="Yes", skipped=False, answered_at="t"),
        HumanAnswer(question="Skipped?", answer=None, skipped=True, answered_at="t"),
    )
    profile = _minimal_profile(human_answers=answers)
    text = render_context_md(profile)
    assert "Answered?" in text
    assert "Yes" in text
    # The skipped question should not show up in the answered-questions block
    # (it will still appear under Remaining Uncertainties, checked separately).
    human_answers_section = text.split("## Human-Provided Answers")[1].split("## Remaining Uncertainties")[0]
    assert "Skipped?" not in human_answers_section


def test_rules_md_states_global_precedence_principle():
    profile = _minimal_profile()
    text = render_rules_md(profile)
    assert "may not weaken Orch's global safety" in text
    assert "always takes precedence" in text.lower() or "always take precedence" in text.lower()


def test_rules_md_does_not_blindly_copy_existing_instructions():
    profile = _minimal_profile(existing_instructions=("Some README-provided instruction.",))
    text = render_rules_md(profile)
    assert "Some README-provided instruction." not in text


def test_rules_md_includes_explicitly_entered_project_rules():
    # Project rules only ever come from what a human explicitly typed into
    # the project-rules edit field (see orch.interactive_init.run_edit_menu)
    # -- never derived automatically from an ordinary question answer.
    import dataclasses

    profile = dataclasses.replace(
        _minimal_profile(), project_rules=("Never touch the legacy/ directory.",)
    )
    text = render_rules_md(profile)
    assert "Never touch the legacy/ directory." in text


def test_rules_md_shows_empty_state_when_no_rules_were_explicitly_entered():
    profile = _minimal_profile()
    assert profile.project_rules == ()
    text = render_rules_md(profile)
    assert "none yet" in text.lower()


def test_ordinary_answer_is_not_promoted_into_rules_md():
    answers = (HumanAnswer(question="Entry point?", answer="main.py", skipped=False, answered_at="t"),)
    profile = _minimal_profile(human_answers=answers)
    text = render_rules_md(profile)
    assert "main.py" not in text
    assert "Entry point?" not in text

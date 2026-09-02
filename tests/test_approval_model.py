from __future__ import annotations

import pytest

from orch.approval_model import ApprovalRequest, ApprovalStatus
from orch.errors import RunStateCorruptionError
from orch.run_model import decide_approval


def _request(**overrides) -> ApprovalRequest:
    defaults: dict[str, object] = dict(
        approval_id="a1",
        run_id="r1",
        plan_id="p1",
        step_id="s1",
        action_type="deploy",
        targets=("config/legacy.json",),
        command_spec=None,
        reason="Deployment requires human approval.",
        requested_at="2026-01-01T00:00:00+00:00",
    )
    defaults.update(overrides)
    return ApprovalRequest(**defaults)


# ---------------------------------------------------------------------------
# Lifecycle: pending / approved / rejected
# ---------------------------------------------------------------------------


def test_new_request_defaults_to_pending():
    req = _request()
    assert req.status == ApprovalStatus.PENDING
    assert req.decided_at is None


def test_decide_approval_approves():
    req = _request()
    decided = decide_approval(req, approved=True, decided_at="2026-01-01T01:00:00+00:00")
    assert decided.status == ApprovalStatus.APPROVED
    assert decided.decided_at == "2026-01-01T01:00:00+00:00"
    assert req.status == ApprovalStatus.PENDING  # original untouched (frozen)


def test_decide_approval_rejects():
    req = _request()
    decided = decide_approval(req, approved=False, decided_at="2026-01-01T01:00:00+00:00")
    assert decided.status == ApprovalStatus.REJECTED


def test_deciding_an_already_decided_request_fails():
    req = _request()
    decided = decide_approval(req, approved=True, decided_at="2026-01-01T01:00:00+00:00")
    with pytest.raises(Exception):
        decide_approval(decided, approved=False, decided_at="2026-01-01T02:00:00+00:00")


def test_deciding_a_rejected_request_again_fails():
    req = _request()
    decided = decide_approval(req, approved=False, decided_at="2026-01-01T01:00:00+00:00")
    with pytest.raises(Exception):
        decide_approval(decided, approved=True, decided_at="2026-01-01T02:00:00+00:00")


# ---------------------------------------------------------------------------
# An approval object causes no execution -- pure state.
# ---------------------------------------------------------------------------


def test_approval_request_has_no_execution_side_effect_hooks():
    assert not hasattr(ApprovalRequest, "execute")
    assert not hasattr(ApprovalRequest, "apply")
    req = _request()
    decide_approval(req, approved=True, decided_at="2026-01-01T01:00:00+00:00")
    # Deciding an approval is only ever a new dataclass value; nothing else
    # observable happens (no filesystem writes, no subprocess calls).


# ---------------------------------------------------------------------------
# Strict serialize/parse
# ---------------------------------------------------------------------------


def test_round_trips_through_dict():
    req = _request()
    restored = ApprovalRequest.from_dict(req.to_dict())
    assert restored == req


def test_decided_request_round_trips():
    req = _request()
    decided = decide_approval(req, approved=True, decided_at="2026-01-01T01:00:00+00:00")
    restored = ApprovalRequest.from_dict(decided.to_dict())
    assert restored == decided


def test_not_a_dict_rejected():
    with pytest.raises(RunStateCorruptionError):
        ApprovalRequest.from_dict("nope")


def test_unknown_field_rejected():
    data = _request().to_dict()
    data["extra"] = "surprise"
    with pytest.raises(RunStateCorruptionError):
        ApprovalRequest.from_dict(data)


def test_unrecognized_status_rejected():
    data = _request().to_dict()
    data["status"] = "maybe"
    with pytest.raises(RunStateCorruptionError):
        ApprovalRequest.from_dict(data)


@pytest.mark.parametrize(
    "key", ["approval_id", "run_id", "plan_id", "step_id", "action_type", "reason", "requested_at"]
)
def test_missing_required_field_rejected(key):
    data = _request().to_dict()
    del data[key]
    with pytest.raises(RunStateCorruptionError):
        ApprovalRequest.from_dict(data)


def test_empty_reason_rejected():
    """`reason` is why a human is being asked to approve something -- an
    empty reason is never valid, exactly like `approval_id`/`run_id`/etc.
    (see orch.approval_model.ApprovalRequest, which declares `reason` with
    no dataclass default, i.e. genuinely required).
    """
    data = _request().to_dict()
    data["reason"] = ""
    with pytest.raises(RunStateCorruptionError):
        ApprovalRequest.from_dict(data)


def test_invalid_decided_at_type_rejected():
    data = _request().to_dict()
    data["decided_at"] = 123
    with pytest.raises(RunStateCorruptionError):
        ApprovalRequest.from_dict(data)

"""Replay a pair of saved edits without a model, external checkout or user data."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.coding import CodingSession
from app.orchestration import AgentOrchestrationService
from app.plans import PlanStore


ORIGINAL = b"price = 10\n"
FIRST = b"price = 12\n"
SECOND = b"price = 12\ntax = 2\n"


def replay(tmp_path, *, stale):
    root = tmp_path / "project"
    root.mkdir()
    source = root / "prices.py"
    source.write_bytes(ORIGINAL)
    db = tmp_path / "plans.db"
    store = PlanStore(db)
    pid = store.create_plan("Update prices", limits={"project_root": str(root)})["plan_id"]
    previous = []
    for run, base, content in [
        ("update", ORIGINAL, FIRST),
        ("tax", ORIGINAL if stale else FIRST, SECOND),
    ]:
        step = store.add_step(pid, title=run, role="implement", file_scope=[source.name],
                              depends_on=previous)
        previous = [step["step_id"]]
        work = tmp_path / run
        work.mkdir()
        (work / source.name).write_bytes(content)
        digest = hashlib.sha256(base).hexdigest()
        files = [{"path": source.name, "operation": "edit", "original_sha256": digest,
                  "new_sha256": hashlib.sha256(content).hexdigest()}]
        store.record_file_candidates(pid, step_id=step["step_id"], agent_run_id=run,
                                     work_copy=str(work), files=files)
        store.save_code_checkpoint(pid, agent_run_id=run, baseline={source.name: digest},
                                   files=files, work_copy=str(work))
    store.set_plan_state(pid, "AWAITING_APPROVAL")
    store.set_plan_state(pid, "ACTIVE")

    # Reopen from disk to cover the recovery path.
    restored = PlanStore(db)
    service = AgentOrchestrationService(plan_store=restored, client_factory=None,
                                        model="offline", project_root=root,
                                        coding_state_root=tmp_path / "integration")
    result = service.integrate(pid)
    assert source.read_bytes() == ORIGINAL
    return result, restored.get_plan(pid), root


@pytest.fixture()
def stale_edits(tmp_path):
    result, plan, _ = replay(tmp_path, stale=True)
    assert not result["ok"]
    return result, plan


def test_stale_successor_is_rejected(stale_edits):
    result, _ = stale_edits
    conflict, = result["conflicts"]
    assert conflict["code"] == "PATCH_FILE_CONFLICT"
    assert conflict["classification"] == "STALE_BASE_REWRITE"
    assert conflict["path"] == "prices.py"


def test_both_candidates_remain_available(stale_edits, tmp_path):
    result, _ = stale_edits
    patches = result["preserved_patches"]
    assert {p["agent_run_id"] for p in patches} == {"update", "tax"}
    assert {p["files"][0]["original_sha256"] for p in patches} == {hashlib.sha256(ORIGINAL).hexdigest()}
    assert (tmp_path / "update" / "prices.py").read_bytes() == FIRST
    assert (tmp_path / "tax" / "prices.py").read_bytes() == SECOND


def test_failed_integration_is_persisted(stale_edits):
    _, plan = stale_edits
    assert plan["delivery_stage"] == "FAILED"


def test_conflict_produces_no_review(stale_edits, tmp_path):
    result, _ = stale_edits
    assert result["integration"] is None
    assert not result.get("review")
    assert not list((tmp_path / "integration").glob("integration-*"))


def test_successor_based_on_first_candidate_can_be_reviewed(tmp_path):
    result, plan, root = replay(tmp_path, stale=False)
    assert result["ok"], result
    assert result["review"]["diff"].strip()
    assert plan["delivery_stage"] == "AWAITING_APPROVAL"
    session = CodingSession.reopen(root, Path(result["state_dir"]))
    assert session.snapshots["prices.py"].current == SECOND

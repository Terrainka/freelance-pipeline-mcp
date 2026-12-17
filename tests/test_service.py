import datetime as dt

import pytest
from conftest import JOB, JOB_ID, PROPOSAL

from freelance_pipeline_mcp.approval import PendingWrites
from freelance_pipeline_mcp.models import JOBS, LOG, PROPOSALS, JobIn, ProposalIn, StatusIn
from freelance_pipeline_mcp.service import PipelineError


def add_job(pipeline, **changes):
    job = JobIn.model_validate(JOB | changes)
    pipeline.save(pipeline.plan_job(job), "test")
    return job.key


def add_proposal(pipeline, job_id=JOB_ID, **changes):
    pipeline.save(pipeline.plan_proposal(ProposalIn.model_validate(PROPOSAL | {"job_id": job_id} | changes)), "test")


def test_confirmation_expires():
    now = [0.0]
    pending = PendingWrites(ttl_seconds=60, clock=lambda: now[0])
    token = pending.add("plan")
    now[0] = 61
    assert pending.take(token) is None


def test_row_changed_after_preview_is_not_overwritten(pipeline):
    add_job(pipeline)
    held = pipeline.hold(pipeline.plan_job(JobIn.model_validate(JOB | {"notes": "from Claude"})))
    pipeline.storage.update(JOBS, JOB_ID, {"notes": "typed by hand"})
    with pytest.raises(PipelineError, match="changed after the preview"):
        pipeline.confirm(held.confirm_token)
    assert pipeline.storage.read(JOBS)[0]["notes"] == "typed by hand"
    assert "rejected" in pipeline.storage.read(LOG)[-1]["result"]


def test_job_without_link_gets_a_stable_id():
    job = JobIn.model_validate(JOB | {"url": None, "title": "Fix: n8n & HubSpot (urgent!)"})
    assert job.key == "2026-11-20-fix-n8n-hubspot-urgent"


def test_status_rules(pipeline):
    add_job(pipeline)
    add_proposal(pipeline)

    def status(**values):
        base = {"job_id": JOB_ID, "status": "declined", "status_date": "2026-11-25"}
        return pipeline.plan_status(StatusIn.model_validate(base | values))

    with pytest.raises(PipelineError, match="before the proposal was sent"):
        status(status_date="2026-11-01")
    with pytest.raises(PipelineError, match="more than the 12"):
        status(connects_refunded=13)
    with pytest.raises(PipelineError, match="opened cannot be false"):
        status(status="viewed", opened=False)
    # Shortlisting can happen from the preview alone, so it says nothing about opening.
    assert "opened" not in status(status="shortlisted").writes[0].values


def test_proposal_turns_a_skipped_job_into_applied(pipeline):
    add_job(pipeline, decision="skip", skip_reason="low budget")
    add_proposal(pipeline)
    assert pipeline.storage.read(JOBS)[0]["decision"] == "apply"


def test_stats_by_month_hook_and_stack(pipeline):
    cases = [
        ("A", "2026-11-02", "no-code", "answer", 10, "viewed", None),
        ("B", "2026-11-10", "code", "answer", 20, "declined", 20),
        ("C", "2026-12-01", "mixed", "pain+proof", 8, "interview", None),
    ]
    for title, day, stack, hook, connects, status, refund in cases:
        key = add_job(pipeline, title=f"Job {title}", date=day, stack=stack, url=None, client=None)
        add_proposal(pipeline, key, date_sent=day, hook_type=hook, connects=connects)
        update = {"job_id": key, "status": status, "status_date": day, "connects_refunded": refund}
        if status == "declined":
            update["opened"] = False
        pipeline.save(pipeline.plan_status(StatusIn.model_validate(update)), "test")

    stats = pipeline.stats()
    answer = next(h for h in stats.by_hook if h.hook_type == "answer")
    assert (answer.sent, answer.opened, answer.not_opened, answer.open_rate) == (2, 1, 1, 50.0)
    pain = next(h for h in stats.by_hook if h.hook_type == "pain+proof")
    assert (pain.unknown, pain.open_rate, pain.replied) == (1, None, 1)
    assert [(m.month, m.spent, m.refunded, m.net) for m in stats.connects_by_month] == [
        ("2026-11", 30, 20, 10),
        ("2026-12", 8, 0, 8),
    ]
    assert [(m.month, m.code_share) for m in stats.stack_by_month] == [("2026-11", 50.0), ("2026-12", 100.0)]
    december = pipeline.stats(dt.date(2026, 12, 1), dt.date(2026, 12, 31))
    assert (december.jobs_evaluated, december.proposals_sent) == (1, 1)


def test_mistyped_cell_is_reported_and_skipped(pipeline):
    add_job(pipeline)
    add_proposal(pipeline)
    pipeline.storage.update(PROPOSALS, JOB_ID, {"connects": "twelve", "date_sent": "20.11.2026"})
    stats = pipeline.stats()
    assert stats.proposals_sent == 1
    assert stats.connects_by_month[0].month == "2026-11"  # 20.11.2026 is understood
    assert any("ignored connects='twelve'" in w for w in stats.warnings)


def test_similar_jobs_ranking_and_filters(pipeline):
    plain = {"url": None, "client": None, "tools": None}
    add_job(pipeline, title="WhatsApp chatbot for clinic", stack="no-code", **plain)
    add_job(pipeline, title="Python invoice extraction", stack="code", budget_max=90, **plain)
    add_job(pipeline, title="Invoice automations in n8n", stack="no-code", **plain)

    found = pipeline.find_similar_jobs("invoice automation")
    assert [r.title for r in found.results] == ["Invoice automations in n8n", "Python invoice extraction"]
    assert found.searched == 3
    assert found.results[0].budget == "$25-$40/hr"
    assert [r.title for r in pipeline.find_similar_jobs("invoice", min_budget=60).results] == [
        "Python invoice extraction"
    ]
    assert pipeline.find_similar_jobs("blockchain").results == []
    with pytest.raises(PipelineError, match="no searchable words"):
        pipeline.find_similar_jobs("for the")

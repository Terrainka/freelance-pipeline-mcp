"""Business logic, independent of MCP and of where the rows live."""

from __future__ import annotations

import datetime as dt
import logging
import math
import re
import secrets
import threading
from collections import Counter, defaultdict
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from .approval import PendingWrites, Plan, RowWrite
from .models import (
    CLIENTS,
    JOBS,
    LOG,
    PROPOSALS,
    REPLIED,
    SHEETS,
    ClientRow,
    ConnectsMonth,
    Decision,
    FieldChange,
    HookStats,
    JobDetails,
    JobIn,
    JobRow,
    LogRow,
    ProposalIn,
    ProposalList,
    ProposalRow,
    ProposalSummary,
    RowChange,
    SheetSpec,
    SimilarJob,
    SimilarJobs,
    Stack,
    StackMonth,
    Stats,
    Status,
    StatusIn,
    WriteResult,
)
from .storage import Row, Storage

logger = logging.getLogger(__name__)
R = TypeVar("R", bound=BaseModel)

SMALL_SAMPLE = 10
SPECS = {sheet.name: sheet for sheet in SHEETS}
STOP_WORDS = frozenset("the and for with from to a an of in on or my our is need".split())


class PipelineError(Exception):
    """A problem the caller can fix. The message goes to the model and the user."""


class Pipeline:
    def __init__(self, storage: Storage, pending: PendingWrites | None = None) -> None:
        self.storage = storage
        self.pending = pending or PendingWrites()
        self._write_lock = threading.Lock()

    # --- reading ---

    def _load(self, sheet: SheetSpec, model: type[R]) -> tuple[list[R], list[str]]:
        """Parse rows. A mistyped cell is ignored with a warning instead of breaking every report."""
        rows: list[R] = []
        warnings: list[str] = []
        for raw in self.storage.read(sheet):
            raw = {name: value for name, value in raw.items() if value is not None}
            raw[sheet.key] = str(raw[sheet.key])
            try:
                rows.append(model.model_validate(raw))
            except ValidationError as exc:
                bad = {str(error["loc"][0]) for error in exc.errors()}
                warnings += [f"{sheet.name} {raw[sheet.key]}: ignored {name}={raw.get(name)!r}" for name in sorted(bad)]
                rows.append(model.model_validate({k: v for k, v in raw.items() if k not in bad}))
        return rows, warnings

    def _raw_row(self, sheet: SheetSpec, key: str) -> Row | None:
        return next((row for row in self.storage.read(sheet) if str(row.get(sheet.key)) == key), None)

    def get_job(self, job_id: str) -> JobDetails:
        jobs, _ = self._load(JOBS, JobRow)
        job = next((j for j in jobs if j.job_id == job_id), None)
        if job is None:
            raise PipelineError(f"No job with job_id {job_id!r}. Use find_similar_jobs to look it up by words.")
        clients, _ = self._load(CLIENTS, ClientRow)
        proposals, _ = self._load(PROPOSALS, ProposalRow)
        return JobDetails(
            job=job,
            client=next((c for c in clients if c.client_id == job.client_id), None),
            proposal=next((p for p in proposals if p.job_id == job_id), None),
        )

    def list_proposals(self, status: Status | None, since: dt.date | None, limit: int) -> ProposalList:
        proposals, _ = self._load(PROPOSALS, ProposalRow)
        titles = {j.job_id: j.title for j in self._load(JOBS, JobRow)[0]}
        chosen = [
            p
            for p in proposals
            if (status is None or p.status is status)
            and (since is None or (p.date_sent is not None and p.date_sent >= since))
        ]
        chosen.sort(key=lambda p: p.date_sent or dt.date.min, reverse=True)
        return ProposalList(
            total=len(chosen),
            results=[ProposalSummary(title=titles.get(p.job_id, ""), proposal=p) for p in chosen[:limit]],
        )

    def find_similar_jobs(
        self,
        query: str,
        stack: Stack | None = None,
        decision: Decision | None = None,
        min_budget: float | None = None,
        limit: int = 5,
    ) -> SimilarJobs:
        """Keyword search. Rare words weigh more, and a word in the title weighs more than one in the notes."""
        terms = list(dict.fromkeys(_words(query)))
        if not terms:
            raise PipelineError("The query has no searchable words")
        jobs, _ = self._load(JOBS, JobRow)
        status = {p.job_id: p.status for p in self._load(PROPOSALS, ProposalRow)[0]}
        indexed = [(job, _word_weights(job)) for job in jobs]
        hits = {term: sum(_term_weight(term, weights) > 0 for _, weights in indexed) for term in terms}

        results = []
        for job, weights in indexed:
            if (stack and job.stack is not stack) or (decision and job.decision is not decision):
                continue
            if min_budget is not None and (job.budget_max or job.budget_min or 0) < min_budget:
                continue
            matched = {t: w for t in terms if (w := _term_weight(t, weights))}
            if not matched:
                continue
            score = sum(w * math.log(1 + len(indexed) / hits[t]) for t, w in matched.items())
            results.append((score * len(matched) / len(terms), job, list(matched)))
        results.sort(key=lambda r: (r[0], r[1].date or dt.date.min), reverse=True)
        return SimilarJobs(
            query=query,
            searched=len(jobs),
            results=[
                SimilarJob(
                    job_id=job.job_id,
                    date=job.date,
                    title=job.title,
                    score=round(score, 2),
                    matched=matched,
                    decision=job.decision,
                    skip_reason=job.skip_reason,
                    stack=job.stack,
                    budget=_budget(job),
                    proposal_status=status.get(job.job_id),
                )
                for score, job, matched in results[:limit]
            ],
        )

    def stats(self, date_from: dt.date | None = None, date_to: dt.date | None = None) -> Stats:
        if date_from and date_to and date_from > date_to:
            raise PipelineError("date_from is after date_to")
        all_jobs, job_warnings = self._load(JOBS, JobRow)
        all_proposals, proposal_warnings = self._load(PROPOSALS, ProposalRow)
        warnings = job_warnings + proposal_warnings

        def inside(day: dt.date | None) -> bool:
            if day is None:
                return date_from is None and date_to is None
            return (date_from is None or day >= date_from) and (date_to is None or day <= date_to)

        jobs = [j for j in all_jobs if inside(j.date)]
        proposals = [p for p in all_proposals if inside(p.date_sent)]

        hooks: dict[str, list[ProposalRow]] = defaultdict(list)
        connects: dict[str, list[ProposalRow]] = defaultdict(list)
        stacks: dict[str, Counter[str]] = defaultdict(Counter)
        for p in proposals:
            hooks[p.hook_type.value if p.hook_type else "not recorded"].append(p)
            connects[_month(p.date_sent)].append(p)
        for j in jobs:
            stacks[_month(j.date)][(j.stack or Stack.UNKNOWN).value] += 1

        by_hook = sorted((_hook_stats(*item) for item in hooks.items()), key=lambda h: h.sent, reverse=True)
        small = [h.hook_type for h in by_hook if h.opened + h.not_opened < SMALL_SAMPLE]
        if small:
            warnings.append(f"Fewer than {SMALL_SAMPLE} known outcomes for: {', '.join(small)}. Too few to compare.")
        unpriced = sum(p.connects is None for p in proposals)
        if unpriced:
            warnings.append(f"{unpriced} proposals have no Connects recorded, so real spending is higher.")

        return Stats(
            date_from=date_from,
            date_to=date_to,
            jobs_evaluated=len(jobs),
            jobs_applied=sum(j.decision is Decision.APPLY for j in jobs),
            jobs_skipped=sum(j.decision is Decision.SKIP for j in jobs),
            proposals_sent=len(proposals),
            by_status=dict(Counter(p.status.value if p.status else "not recorded" for p in proposals)),
            by_hook=by_hook,
            connects_by_month=[_connects_month(*item) for item in sorted(connects.items())],
            stack_by_month=[_stack_month(*item) for item in sorted(stacks.items())],
            warnings=warnings,
        )

    # --- preparing writes ---

    def _upsert(self, sheet: SheetSpec, key: str, values: Row, on_create: Row | None = None) -> RowWrite:
        """Only the given values change: a field left out never erases what is already saved."""
        before = self._raw_row(sheet, key)
        values = {name: value for name, value in values.items() if value is not None}
        if before is None:
            return RowWrite(sheet.name, key, None, {sheet.key: key, **(on_create or {}), **values})
        changed = {name: value for name, value in values.items() if not _same(before.get(name), value)}
        return RowWrite(sheet.name, key, before, changed)

    def plan_job(self, job: JobIn) -> Plan:
        values = _cells(job.model_dump(exclude={"client"}))
        writes = []
        if job.client:
            first_seen: Row = {"first_seen": job.date.isoformat()}
            writes.append(self._upsert(CLIENTS, job.client.key, _cells(job.client.model_dump()), on_create=first_seen))
            values["client_id"] = job.client.key
        writes.append(self._upsert(JOBS, job.key, values))
        return Plan("log_job", writes)

    def plan_proposal(self, proposal: ProposalIn) -> Plan:
        if self._raw_row(JOBS, proposal.job_id) is None:
            raise PipelineError(f"No job with job_id {proposal.job_id!r}. Log the job first with log_job.")
        values = _cells(proposal.model_dump(exclude={"job_id"}))
        created: Row = {"status": Status.SUBMITTED.value, "status_date": proposal.date_sent.isoformat()}
        return Plan(
            "log_proposal",
            [
                self._upsert(PROPOSALS, proposal.job_id, values, on_create=created),
                # A job that got a proposal was not skipped, so keep Jobs in step.
                self._upsert(JOBS, proposal.job_id, {"decision": Decision.APPLY.value}),
            ],
        )

    def plan_status(self, update: StatusIn) -> Plan:
        current = next((p for p in self._load(PROPOSALS, ProposalRow)[0] if p.job_id == update.job_id), None)
        if current is None:
            raise PipelineError(f"No proposal for job_id {update.job_id!r}. Log it first with log_proposal.")
        if current.date_sent and update.status_date < current.date_sent:
            raise PipelineError(f"status_date is before the proposal was sent ({current.date_sent})")
        if update.status is Status.VIEWED and update.opened is False:
            raise PipelineError("Status 'viewed' means the client opened the proposal, so opened cannot be false")
        if current.connects is not None and (update.connects_refunded or 0) > current.connects:
            raise PipelineError(f"connects_refunded is more than the {current.connects} Connects spent")
        values = _cells(update.model_dump(exclude={"job_id"}))
        if update.status is Status.VIEWED:
            values["opened"] = True
        return Plan("update_status", [self._upsert(PROPOSALS, update.job_id, values)])

    # --- confirming and saving ---

    @staticmethod
    def preview(plan: Plan) -> list[RowChange]:
        return [
            RowChange(
                sheet=write.sheet,
                action="create" if write.before is None else "update",
                key=write.key,
                changes=[
                    FieldChange(field=name, before=(write.before or {}).get(name), after=value)
                    for name, value in write.values.items()
                ],
            )
            for write in plan.writes
            if write.values
        ]

    def hold(self, plan: Plan) -> WriteResult:
        """Nothing is saved yet: return the preview and a token."""
        rows = self.preview(plan)
        if not rows:
            return WriteResult(status="nothing_to_change", message="The sheet already has exactly this data.")
        return WriteResult(
            status="needs_confirmation",
            rows=rows,
            confirm_token=self.pending.add(plan),
            expires_in_seconds=self.pending.ttl_seconds,
            message="NOT SAVED YET. Show these changes to the user and ask. Call confirm_write only after they agree.",
        )

    def confirm(self, token: str) -> WriteResult:
        plan = self.pending.take(token)
        if plan is None:
            raise PipelineError("This confirmation is unknown, already used or expired. Nothing was saved; start over.")
        return self.save(plan, approved_by="confirm_write")

    def save(self, plan: Plan, approved_by: str) -> WriteResult:
        writes = [write for write in plan.writes if write.values]
        saved: list[str] = []
        with self._write_lock:
            for write in writes:
                if self._raw_row(SPECS[write.sheet], write.key) != write.before:
                    self._log(plan, "rejected: row changed after the preview", approved_by)
                    raise PipelineError(
                        f"{write.sheet} row {write.key!r} changed after the preview. Nothing was saved; start over."
                    )
            try:
                for write in writes:
                    spec = SPECS[write.sheet]
                    if write.before is None:
                        self.storage.append(spec, write.values)
                    else:
                        self.storage.update(spec, write.key, write.values)
                    saved.append(write.sheet)
            except Exception as exc:
                done = ", ".join(saved) or "nothing"
                self._log(plan, f"failed, saved before the error: {done} ({type(exc).__name__})", approved_by)
                raise
            self._log(plan, "written", approved_by)
        return WriteResult(
            status="written", rows=self.preview(plan), message=f"Saved to {', '.join(saved)} and recorded in Log."
        )

    def decline(self, plan: Plan) -> WriteResult:
        self._log(plan, "declined", "client form")
        return WriteResult(status="declined", message="The user declined. Nothing was saved.")

    def _log(self, plan: Plan, result: str, answered_in: str) -> None:
        now = dt.datetime.now(dt.UTC)
        entry = LogRow(
            log_id=f"{now:%Y%m%d%H%M%S}-{secrets.token_hex(3)}",
            ts=now.isoformat(timespec="seconds"),
            tool=plan.tool,
            key=plan.writes[0].key if plan.tool != "log_job" else plan.writes[-1].key,
            result=result,
            answered_in=answered_in,
            details="; ".join(
                f"{row.sheet} {row.action}: {', '.join(change.field for change in row.changes)}"
                for row in self.preview(plan)
            ),
        )
        logger.info("%s %s: %s", entry.tool, entry.key, entry.result)
        try:
            self.storage.append(LOG, _cells(entry.model_dump()))
        except Exception:
            # The row itself is saved, or the real error is being raised. Do not hide either behind the log.
            logger.exception("Could not write to the Log sheet")


# --- helpers ----------------------------------------------------------------


def _cells(values: dict[str, Any]) -> Row:
    """Model values to sheet cells: dates and enums as text, lists as 'a, b'."""
    row: Row = {}
    for name, value in values.items():
        if isinstance(value, dt.date):
            row[name] = value.isoformat()
        elif isinstance(value, list):
            row[name] = ", ".join(value)
        elif isinstance(value, str):
            row[name] = str(value)  # StrEnum -> plain str
        else:
            row[name] = value
    return row


def _same(saved: Any, new: Any) -> bool:
    """Compare a saved cell with a new value. SQLite keeps booleans as 1/0, and people type TRUE by hand."""
    if saved is None or new is None:
        return saved is new
    if isinstance(new, bool):
        return str(saved).lower() in (("true", "1") if new else ("false", "0"))
    return saved == new or str(saved) == str(new)


def _words(text: str) -> list[str]:
    words = (w.strip("._-") for w in re.findall(r"[\w.+#-]+", text.lower().replace("ё", "е")))
    return [w for w in words if w and w not in STOP_WORDS]


def _word_weights(job: JobRow) -> dict[str, float]:
    weights: dict[str, float] = {}
    for text, weight in (
        (job.title, 3.0),
        (" ".join(job.tools or []), 2.5),
        (job.category, 2.0),
        (job.pains, 1.0),
        (job.notes, 0.5),
    ):
        for word in _words(text or ""):
            weights[word] = max(weights.get(word, 0.0), weight)
    return weights


def _term_weight(term: str, weights: dict[str, float]) -> float:
    """Exact word, or a close form: 'automations' finds 'automation', at a small discount."""
    if term in weights:
        return weights[term]
    return 0.8 * max((weight for word, weight in weights.items() if _same_stem(word, term)), default=0.0)


def _same_stem(a: str, b: str) -> bool:
    short, long = sorted((a, b), key=len)
    return len(short) >= 5 and len(long) - len(short) <= 3 and long.startswith(short[: max(5, len(short) - 2)])


def _month(day: dt.date | None) -> str:
    return f"{day:%Y-%m}" if day else "no date"


def _budget(job: JobRow) -> str | None:
    amounts = [f"${value:g}" for value in dict.fromkeys((job.budget_min, job.budget_max)) if value is not None]
    if not amounts:
        return None
    return "-".join(amounts) + {"hourly": "/hr", "fixed": " fixed"}.get(job.budget_type or "", "")


def _hook_stats(name: str, group: list[ProposalRow]) -> HookStats:
    opened = sum(p.opened is True for p in group)
    not_opened = sum(p.opened is False for p in group)
    known = opened + not_opened
    return HookStats(
        hook_type=name,
        sent=len(group),
        opened=opened,
        not_opened=not_opened,
        unknown=len(group) - known,
        known=known,
        open_rate=round(100 * opened / known, 1) if known else None,
        replied=sum(p.status in REPLIED for p in group),
    )


def _connects_month(month: str, group: list[ProposalRow]) -> ConnectsMonth:
    spent = sum(p.connects or 0 for p in group)
    refunded = sum(p.connects_refunded or 0 for p in group)
    return ConnectsMonth(month=month, proposals=len(group), spent=spent, refunded=refunded, net=spent - refunded)


def _stack_month(month: str, counts: Counter[str]) -> StackMonth:
    no_code, code, mixed = counts["no-code"], counts["code"], counts["mixed"]
    known = no_code + code + mixed
    return StackMonth(
        month=month,
        no_code=no_code,
        code=code,
        mixed=mixed,
        unknown=counts["unknown"],
        code_share=round(100 * (code + mixed) / known, 1) if known else None,
    )

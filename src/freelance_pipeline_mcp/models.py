"""Data models: what a row in each sheet looks like and what each tool returns."""

from __future__ import annotations

import datetime as dt
import re
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator


class Stack(StrEnum):
    NO_CODE = "no-code"
    CODE = "code"
    MIXED = "mixed"
    UNKNOWN = "unknown"


class Decision(StrEnum):
    APPLY = "apply"
    SKIP = "skip"


class BudgetType(StrEnum):
    HOURLY = "hourly"
    FIXED = "fixed"
    UNKNOWN = "unknown"


class HookType(StrEnum):
    """What the first 200 characters of the proposal lead with."""

    ANSWER = "answer"  # answers the client's own question
    PAIN_PROOF = "pain+proof"  # the client's pain plus evidence
    HIDDEN_RISK = "hidden-risk"  # a risk the client has not mentioned
    FIRST_STEP = "first-step"  # the concrete first step
    OTHER = "other"


class Status(StrEnum):
    SUBMITTED = "submitted"
    VIEWED = "viewed"
    SHORTLISTED = "shortlisted"
    INTERVIEW = "interview"
    OFFER = "offer"
    HIRED = "hired"
    DECLINED = "declined"
    ARCHIVED = "archived"


REPLIED = {Status.INTERVIEW, Status.OFFER, Status.HIRED}


def _split_list(value: Any) -> Any:
    """A sheet cell holds a list as "n8n, Claude"; accept that and real lists."""
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


def _parse_date(value: Any) -> Any:
    """Accept 13.12.2026 too: people type dates into the sheet by hand."""
    if isinstance(value, str):
        match = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", value.strip())
        if match:
            day, month, year = match.groups()
            return f"{year}-{int(month):02d}-{int(day):02d}"
    return value


def _not_in_future(value: dt.date) -> dt.date:
    # One day of slack: the client may be ahead of the server's time zone.
    if value > dt.date.today() + dt.timedelta(days=1):
        raise ValueError(f"{value} is in the future")
    return value


TextList = Annotated[list[str], BeforeValidator(_split_list)]
PastDate = Annotated[dt.date, BeforeValidator(_parse_date)]
Percent = Annotated[float, Field(ge=0, le=100)]
Money = Annotated[float, Field(ge=0)]
Count = Annotated[int, Field(ge=0)]

JOB_URL = re.compile(r"~0[0-9a-z]{10,}")


def slugify(text: str, limit: int = 48) -> str:
    slug = re.sub(r"[^\w]+", "-", text.lower()).strip("-_")
    return slug[:limit].strip("-")


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ClientIn(_Input):
    """The client behind a job. Upwork hides names, so use a recognisable alias."""

    alias: str = Field(min_length=2, max_length=80, description="Short label, e.g. 'Tax firm, Long Beach'")
    country: str | None = None
    payment_verified: bool | None = None
    hire_rate: Percent | None = Field(None, description="Percent, 0-100")
    total_spent: Money | None = Field(None, description="USD")
    hires: Count | None = None
    avg_hourly_paid: Money | None = Field(None, description="USD per hour the client paid on average")
    rating: Annotated[float, Field(ge=0, le=5)] | None = None
    notes: str | None = None

    @property
    def key(self) -> str:
        country = self.country or ""
        return slugify(self.alias if country.lower() in self.alias.lower() else f"{self.alias} {country}")


class JobIn(_Input):
    """A job posting that was evaluated."""

    title: str = Field(min_length=3, max_length=200)
    date: PastDate = Field(description="Day the job was evaluated, YYYY-MM-DD")
    url: str | None = Field(None, description="Upwork job link, if known")
    decision: Decision
    skip_reason: str | None = Field(None, description="Required when decision is 'skip'")
    budget_type: BudgetType | None = None
    budget_min: Money | None = Field(None, description="USD: per hour if hourly, total if fixed")
    budget_max: Money | None = None
    connects_cost: Count | None = None
    proposals_at_view: Count | None = Field(None, description="Proposals the job already had")
    stack: Stack | None = Field(None, description="no-code: n8n/Make/Zapier; code: Python etc.; mixed: both")
    tools: TextList | None = Field(None, description="Tools named by the client, e.g. ['n8n', 'HubSpot']")
    category: str | None = Field(None, description="Topic, e.g. 'lead qualification'")
    score: Annotated[int, Field(ge=1, le=10)] | None = Field(None, description="Fit, 1-10")
    pains: str | None = Field(None, description="What the client struggles with")
    notes: str | None = None
    client: ClientIn | None = None

    _date = field_validator("date")(_not_in_future)

    @field_validator("url")
    @classmethod
    def _clean_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        match = JOB_URL.search(value)
        if not match:
            raise ValueError("not an Upwork job link: expected an id like ~021234567890")
        return f"https://www.upwork.com/jobs/{match.group()}"

    @model_validator(mode="after")
    def _consistent(self) -> JobIn:
        if self.decision is Decision.SKIP and not self.skip_reason:
            raise ValueError("skip_reason is required when decision is 'skip'")
        if self.budget_min is not None and self.budget_max is not None and self.budget_min > self.budget_max:
            raise ValueError("budget_min is greater than budget_max")
        return self

    @property
    def key(self) -> str:
        """The Upwork id if there is a link, otherwise date + title."""
        if self.url and (match := JOB_URL.search(self.url)):
            return match.group()
        return f"{self.date.isoformat()}-{slugify(self.title)}"


class ProposalIn(_Input):
    """A proposal that was sent. Upwork allows one per job, so job_id is the key."""

    job_id: str = Field(description="job_id of a job already in the Jobs sheet")
    date_sent: PastDate
    connects: Count = Field(description="Connects spent, boost included")
    boosted: bool = False
    hook_type: HookType = Field(description="What the first 200 characters lead with")
    hook_text: str | None = Field(None, max_length=200, description="First 200 characters of the cover letter")
    rate: str | None = Field(None, description="Rate offered, e.g. '$25/hr' or '$500 fixed'")
    proposals_at_submit: Count | None = None
    first_case: str | None = Field(None, description="Portfolio case shown first")
    notes: str | None = None

    _date = field_validator("date_sent")(_not_in_future)


class StatusIn(_Input):
    job_id: str
    status: Status
    status_date: PastDate
    opened: bool | None = Field(
        None, description="Did the client open the proposal? Set only when Upwork shows it. 'viewed' implies true."
    )
    connects_refunded: Count | None = Field(None, description="Connects Upwork returned, if any")
    notes: str | None = None

    _date = field_validator("status_date")(_not_in_future)


# --- rows as stored ---------------------------------------------------------


class _Row(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ClientRow(_Row):
    client_id: str
    alias: str = ""
    country: str | None = None
    payment_verified: bool | None = None
    hire_rate: float | None = None
    total_spent: float | None = None
    hires: int | None = None
    avg_hourly_paid: float | None = None
    rating: float | None = None
    first_seen: PastDate | None = None
    notes: str | None = None


class JobRow(_Row):
    job_id: str
    date: PastDate | None = None
    title: str = ""
    url: str | None = None
    client_id: str | None = None
    decision: Decision | None = None
    skip_reason: str | None = None
    budget_type: BudgetType | None = None
    budget_min: float | None = None
    budget_max: float | None = None
    connects_cost: int | None = None
    proposals_at_view: int | None = None
    stack: Stack | None = None
    tools: TextList | None = None
    category: str | None = None
    score: int | None = None
    pains: str | None = None
    notes: str | None = None


class ProposalRow(_Row):
    job_id: str
    date_sent: PastDate | None = None
    connects: int | None = None
    connects_refunded: int | None = None
    boosted: bool | None = None
    hook_type: HookType | None = None
    hook_text: str | None = None
    rate: str | None = None
    proposals_at_submit: int | None = None
    first_case: str | None = None
    status: Status | None = None
    status_date: PastDate | None = None
    opened: bool | None = None
    notes: str | None = None


class LogRow(_Row):
    log_id: str
    ts: str
    tool: str
    key: str
    result: str
    answered_in: str
    details: str = ""


class SheetSpec(BaseModel):
    name: str
    key: str
    row: type[BaseModel]

    @property
    def columns(self) -> list[str]:
        return list(self.row.model_fields)


JOBS = SheetSpec(name="Jobs", key="job_id", row=JobRow)
PROPOSALS = SheetSpec(name="Proposals", key="job_id", row=ProposalRow)
CLIENTS = SheetSpec(name="Clients", key="client_id", row=ClientRow)
LOG = SheetSpec(name="Log", key="log_id", row=LogRow)
SHEETS = [JOBS, PROPOSALS, CLIENTS, LOG]


# --- tool results -----------------------------------------------------------


class FieldChange(BaseModel):
    field: str
    before: str | int | float | bool | None = None
    after: str | int | float | bool | None = None


class RowChange(BaseModel):
    sheet: str
    action: Literal["create", "update"]
    key: str
    changes: list[FieldChange]


class WriteResult(BaseModel):
    status: Literal["needs_confirmation", "written", "declined", "nothing_to_change"]
    rows: list[RowChange] = []
    confirm_token: str | None = Field(None, description="Pass to confirm_write after the user agrees")
    expires_in_seconds: int | None = None
    message: str


class JobDetails(BaseModel):
    job: JobRow
    client: ClientRow | None = None
    proposal: ProposalRow | None = None


class SimilarJob(BaseModel):
    job_id: str
    date: dt.date | None
    title: str
    score: float = Field(description="Relevance, higher is closer. Only comparable within one search.")
    matched: list[str]
    decision: Decision | None
    skip_reason: str | None
    stack: Stack | None
    budget: str | None
    proposal_status: Status | None


class SimilarJobs(BaseModel):
    query: str
    searched: int
    results: list[SimilarJob]


class ProposalSummary(BaseModel):
    title: str
    proposal: ProposalRow


class ProposalList(BaseModel):
    total: int
    results: list[ProposalSummary]


class HookStats(BaseModel):
    hook_type: str
    sent: int
    opened: int
    not_opened: int
    unknown: int = Field(description="Proposals where it is not known whether the client opened them")
    known: int = Field(description="Proposals where it is known whether the client opened them: opened + not_opened")
    open_rate: float | None = Field(
        description="opened / known * 100: the share opened among proposals with a known outcome. Null if known is 0"
    )
    replied: int = Field(description="Interview, offer or hire")


class ConnectsMonth(BaseModel):
    month: str
    proposals: int
    spent: int
    refunded: int
    net: int


class StackMonth(BaseModel):
    month: str
    no_code: int
    code: int
    mixed: int
    unknown: int
    code_share: float | None = Field(description="Percent of jobs needing code (code + mixed) among known stacks")


class Stats(BaseModel):
    date_from: dt.date | None
    date_to: dt.date | None
    jobs_evaluated: int
    jobs_applied: int
    jobs_skipped: int
    proposals_sent: int
    by_status: dict[str, int]
    by_hook: list[HookStats]
    connects_by_month: list[ConnectsMonth]
    stack_by_month: list[StackMonth]
    warnings: list[str] = Field(description="Small samples and unreadable cells. Tell the user about them.")

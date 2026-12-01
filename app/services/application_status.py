"""
What an application's status means — one place, so the batch, the agent, the
inbox watcher and the UI cannot disagree.

Production symptom (2026-11-30): nine applications were shown REJECTED with a
Run Auto button. None had been submitted. Their jobs had closed (a jobs.ch
vacancy expired; a foreign listing leaked in from an aggregator) and the code
that found out had no status for "the job went away", so it wrote `rejected`
— which everywhere else means an employer turned the candidate down. The agent
meanwhile put the same situation back to `draft`, so Run Auto offered a dead
job again on every page load.

`closed` means: the job closed before we applied, nothing was submitted.
`rejected` means: we applied and the employer said no — only an employer's
e-mail sets it.
"""

#: The job closed before anything was submitted.
JOB_CLOSED = "closed"

#: An application in one of these was sent to the employer.
SUBMITTED_STATUSES = ("applied", "interviewing", "offered", "rejected")

#: Auto-apply may start (or retry) only from these.
RUNNABLE_STATUSES = ("draft", "prepared", "requires_intervention")


def mark_job_closed(application, reason: str) -> None:
    """Record that the job closed before applying. Never on a submitted
    application: its history stays as the employer left it."""
    if application.status in SUBMITTED_STATUSES:
        return
    application.status = JOB_CLOSED
    application.intervention_message = f"[job_closed] {reason}"[:500]


# ── The same role at the same employer is applied to once ────────────────────
import re as _re

#: Words that are not part of an employer's identity. Data, not logic (§0.1).
_EMPLOYER_NOISE = {
    "ag", "gmbh", "sa", "sàrl", "sarl", "ltd", "llc", "inc", "plc", "bv", "nv", "spa", "srl", "kg", "co",
    "group", "holding", "holdings", "jobs", "job", "careers", "career", "karriere", "stellen", "emplois",
    "switzerland", "schweiz", "suisse", "svizzera", "swiss", "international", "the",
}
#: Title overlap at or above which two postings are the same role.
SAME_ROLE_OVERLAP = 0.8


def employer_core(name: str) -> str:
    """'EY (Ernst & Young AG)' and 'EY Switzerland Jobs' are both 'ey'."""
    n = _re.sub(r"\([^)]*\)", " ", (name or "").lower())
    toks = [t for t in _re.findall(r"[a-z0-9äöüéèàç&+]+", n) if t not in _EMPLOYER_NOISE]
    return " ".join(toks)


def same_role(title_a: str, title_b: str) -> bool:
    from app.services.claim_grounding import _title_tokens
    a, b = _title_tokens(title_a), _title_tokens(title_b)
    if not a or not b:
        return False
    # Against the LONGER title: "Head of IT" is not "Head of IT Strategy & PMO".
    return len(a & b) / max(len(a), len(b)) >= SAME_ROLE_OVERLAP


def find_duplicate_application(db, user_id: int, company: str, title: str, exclude_id=None):
    """
    An existing application for the same role at the same employer, or None.

    2026-12-01: EY's "Senior Manager / Director - Technology Consulting - Supply
    Chain Planning" was applied to as "EY Switzerland Jobs" (#34) and offered
    again the next day via job-room as "EY (Ernst & Young AG)" — the duplicate
    check compared company strings and would have sent a second application. A
    `closed` application does not count: a re-posted role may be applied to.
    """
    from app.models.database import JobApplication, JobOpportunity
    core = employer_core(company)
    if not core or not title:
        return None
    rows = (db.query(JobApplication, JobOpportunity)
            .join(JobOpportunity, JobOpportunity.id == JobApplication.job_opportunity_id)
            .filter(JobApplication.user_id == user_id, JobApplication.status != JOB_CLOSED).all())
    for app_row, job in rows:
        if exclude_id is not None and app_row.id == exclude_id:
            continue
        if employer_core(job.company) == core and same_role(job.title, title):
            return app_row
    return None

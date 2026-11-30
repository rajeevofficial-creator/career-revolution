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

"""
Application status from the mailbox must be read smartly.

Production symptoms (2026-11-29):
* Novartis showed "interviewing" from an acknowledgement — "interview" was checked
  before "application received", on bare phrases like "interview with".
* EY's two "Thank you for applying to EY" mails (one per role) were collapsed into
  one, and neither was linked: titles sat beyond 2,000 chars of raw HTML.
* Julius Baer's rejection was not linked (company stored as "CH10 - BJB Bank
  Julius Baer", sender juliusbaer.com), then an older receipt flipped it back.
"""

from types import SimpleNamespace as NS

from app.services.inbox_watcher import _classify_email, html_to_text, pick_application_for_email


def _app(i, company, title, status="requires_intervention"):
    return NS(id=i, status=status, application_url="", job_opportunity=NS(company=company, title=title, application_url=""))


def test_acknowledgement_with_a_conditional_interview_is_a_confirmation():
    body = ("Thank you for your interest. We will review your application. If your profile matches, "
            "we will contact you to arrange an interview with the team.")
    assert _classify_email("Your Application to Director, AI Foundations Engineering (2 Openings)",
                           "novartis@myworkday.com", body) == "submission_confirmed"


def test_real_invitation_is_an_interview():
    assert _classify_email("Next steps", "hr@x.com", "We would like to invite you to an interview. Please select a time slot.") == "interview"
    assert _classify_email("Interview invitation – Director AI", "hr@x.com", "See details.") == "interview"


def test_rejection_wins_over_interview_mentions():
    body = "Thank you for the interview. We regret to inform you that we will not proceed with your application."
    assert _classify_email("Your application", "hr@x.com", body) == "rejection"


def test_html_mail_is_read_as_text():
    html = "<html><head><style>body{font-family:Verdana}</style></head><body><p>Thank you&nbsp;for applying</p></body></html>"
    assert html_to_text(html) == "Thank you for applying"


def test_mail_is_linked_to_the_named_role_among_several_at_one_employer():
    apps = [_app(2, "EY Switzerland Jobs", "Senior Manager - Technology Consulting - Cyber Security"),
            _app(7, "EY Switzerland Jobs", "Manager / Senior Manager - People Consulting, Change & Transformation"),
            _app(5, "EY Switzerland Jobs", "Consultant Swiss Individual Tax Zug (Graduate)")]
    body = "dear rajeev sharma, thank you for your interest in ey and the manager / senior manager - people consulting, change & transformation role."
    assert pick_application_for_email(apps, "talentattraction@ey.com", "thank you for applying to ey", body).id == 7


def test_unnamed_role_among_several_links_nothing():
    apps = [_app(2, "EY Switzerland Jobs", "Senior Manager - Technology Consulting"),
            _app(7, "EY Switzerland Jobs", "People Consulting Manager")]
    assert pick_application_for_email(apps, "talent@ey.com", "welcome to ey", "thanks for creating a profile") is None


def test_employer_found_through_the_sender_domain():
    apps = [_app(4, "CH10 - BJB Bank Julius Baer &amp; Co. Ltd.", "IT Team Lead for Business Process & Content Management", "applied")]
    assert pick_application_for_email(apps, "hr connect <noreply.hrconnect@juliusbaer.com>",
                                      "your application for the position it team lead", "we regret to inform you").id == 4


def test_a_word_in_the_sender_is_not_a_company_by_accident():
    """'jobs' used to count as a company word and matched any mail containing it."""
    apps = [_app(1, "Some Jobs AG", "Head of IT")]
    assert pick_application_for_email(apps, "alerts@jobs.ch", "new jobs for you", "") is None


def test_status_from_mail_carries_sender_and_date():
    """'Employer Update: <subject>' alone read as an unsupported claim; the note
    must let the user find the mail."""
    import pathlib
    src = pathlib.Path("app/services/inbox_watcher.py").read_text(encoding="utf-8")
    assert 'evidence = f"{subject} — from {from_addr[:60]} on {date_str[:31]}"' in src
    assert 'f"Rejected by email: {evidence}"' in src


def test_a_confirmation_subject_is_not_downgraded_by_body_words():
    """Swiss Re, 2026-11-30: 'Thank you for your application' was filed as
    action_required because the body mentioned a possible assessment."""
    body = "We have received your application. Selected candidates may be invited to an online assessment."
    assert _classify_email("Thank you for your application", "Swiss Re MyHR System <donotreply_careers@swissreservices.com>", body) == "submission_confirmed"
    assert _classify_email("Complete and Submit Your Job Application", "talent@ey.com", "you didn't submit it") == "action_required"

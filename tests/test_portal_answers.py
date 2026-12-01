"""
Auto-apply must never submit an answer the profile does not support.

Every test here pins a value that was actually submitted to a real employer on
the 2026-11-26..28 runs (see app/services/portal_answers.py for the list).
"""

import pathlib
import re

import pytest

from app.services.portal_answers import choose_option, targets_for_question

PROFILE = {
    "nationality": "India",
    "location": "Arisdörferstrasse 7, 4414 Füllinsdorf",
    "languages": ["English (Fluent)", "German (Professional)"],
    "portal_defaults": {
        "gender": "Male", "salutation": "Mr", "referral_source": "LinkedIn",
        "require_sponsorship": "No", "work_authorized_ch": "Yes", "previously_employed": "No",
    },
}


class TestChooseOption:
    def test_india_is_not_british_indian_ocean_territory(self):
        """Endress+Hauser and Julius Baer received 'British Indian Ocean Territory'."""
        opts = ["Select", "Afghanistan", "British Indian Ocean Territory", "India"]
        assert choose_option(["India"], opts) == 3

    def test_india_with_no_india_option_selects_nothing(self):
        opts = ["Afghanistan", "British Indian Ocean Territory", "Indonesia"]
        assert choose_option(["India"], opts) is None

    def test_no_match_never_falls_back_to_the_first_option(self):
        """EY's Country field was set to AFGHANISTAN 13 times in one run."""
        assert choose_option(["Switzerland"], ["AFGHANISTAN", "ALBANIA", "ALGERIA"]) is None

    def test_male_is_not_female(self):
        """'female'.includes('male') selected Female on an EY form."""
        assert choose_option(["Male"], ["Female", "Male"]) == 1
        assert choose_option(["Male"], ["Female", "Divers"]) is None

    def test_language_level_is_matched_not_defaulted_to_beginner(self):
        """Julius Baer received 'A1 - beginner' for every language."""
        opts = ["A1 - beginner", "A2", "B2 - upper intermediate", "C1 - advanced"]
        assert choose_option(["professional"], opts) == 3  # 'advanced' outranks 'b2' in the alias order
        assert choose_option(["native"], ["A1 - beginner", "B1"]) is None

    def test_decorated_and_translated_options_match(self):
        assert choose_option(["Switzerland"], ["Germany (+49)", "Switzerland (+41)"]) == 1
        assert choose_option(["Mr"], ["No Selection", "Mr.", "Ms."]) == 1
        assert choose_option(["yes"], ["Ja", "Nein"]) == 0
        assert choose_option(["India"], ["Schweiz", "Indien"]) == 1

    def test_ambiguous_token_match_selects_nothing(self):
        assert choose_option(["Basel"], ["Basel-Stadt", "Basel-Landschaft"]) is None


class TestTargetsForQuestion:
    def test_nationality_comes_from_the_profile(self):
        """Julius Baer's nationality question was answered 'Swiss' for an Indian national."""
        assert targets_for_question("Nationality", PROFILE) == ["India"]

    def test_country_of_residence_is_derived_from_the_address(self):
        assert targets_for_question("Country/Region of Residence", PROFILE) == ["Switzerland"]

    def test_unknown_fact_is_not_answered(self):
        """Lonza's canton was submitted as 'Aargau'; the profile holds no canton."""
        assert targets_for_question("Canton", PROFILE) is None
        assert targets_for_question("What is your favourite colour?", PROFILE) is None

    def test_gender_is_never_assumed(self):
        no_gender = {**PROFILE, "portal_defaults": {k: v for k, v in PROFILE["portal_defaults"].items() if k != "gender"}}
        assert targets_for_question("Gender", no_gender) is None

    def test_veteran_question_declines(self):
        """Novartis received 'I identify as one or more of the classifications of protected veterans'."""
        t = targets_for_question("Protected veteran status", PROFILE)
        opts = ["I identify as one or more of the classifications of protected veterans",
                "I am not a protected veteran", "I don't wish to answer"]
        assert choose_option(t, opts) == 1

    def test_authorisation_and_sponsorship_use_the_users_answers(self):
        assert targets_for_question("Are you legally authorized to work in Switzerland?", PROFILE) == ["yes"]
        assert targets_for_question("Will you require visa sponsorship?", PROFILE) == ["no"]

    def test_language_proficiency_reads_the_profile_level(self):
        assert targets_for_question("German language proficiency", PROFILE) == ["professional"]


class TestNoGuessingLeftInTheApplyEngine:
    """Structural: the patterns that produced the false answers must not return."""

    SRC = ["agents/apply_engine/form_filler.py", "agents/apply_engine/orchestrator.py"]

    @pytest.mark.parametrize("path", SRC)
    def test_no_first_option_fallback(self, path):
        src = pathlib.Path(path).read_text(encoding="utf-8")
        for pat in ("fallbackEl", "fallback_pair", "prompt_loc.first.click", "ac_opt.first.click"):
            assert pat not in src, f"{pat} in {path}: selects an option because it is first"

    def test_no_personal_literals_in_apply_code(self):
        for path in self.SRC + ["agents/auto_apply_agent.py"]:
            src = pathlib.Path(path).read_text(encoding="utf-8")
            assert "1976" not in re.sub(r'""".*?"""', "", src, flags=re.S), f"hardcoded DOB in {path}"
            assert "Senior Engagement Director" not in src
            assert "09/2018" not in src


class TestSuccessIsNotRecordedAsIntervention:
    async def test_successfactors_title_is_a_confirmation(self):
        """EY #2/#7 sat on 'Successfully Applied to ...' and were recorded as needing intervention."""
        from agents.apply_engine.orchestrator import ApplyOrchestrator

        class _Page:
            async def query_selector(self, sel):
                return None
            async def title(self):
                return "Career Opportunities: Successfully Applied to Senior Manager (1759311)"
            async def inner_text(self, sel):
                return "Job search  Sign out"

        orch = ApplyOrchestrator.__new__(ApplyOrchestrator)
        assert await orch._check_success(_Page()) is True

    def test_success_is_checked_before_the_budget_guard(self):
        src = pathlib.Path("agents/apply_engine/orchestrator.py").read_text(encoding="utf-8")
        assert src.index("await self._check_success(page)") < src.index("pause_reason = self.budget_verdict(")


class TestEmailVerificationBelongsToThisApplication:
    def _svc(self):
        from app.services.email_verification import EmailVerificationService
        return EmailVerificationService.__new__(EmailVerificationService)

    def test_another_employers_password_reset_is_ignored(self):
        """A Swiss Re run opened a Lonza password-reset link."""
        r = self._svc()._extract_verification_from_email(
            "Reset your password for your candidate account", "lonza@otp.workday.com",
            "https://lonza.wd3.myworkdayjobs.com/Lonza_Careers/passwordreset/abcdefghijklmnop", "",
            "Swiss Re Careers Switzerland", "career2.successfactors.eu")
        assert r is None

    def test_another_employers_verification_is_ignored(self):
        r = self._svc()._extract_verification_from_email(
            "Please verify your account", "novartis@myworkday.com",
            "https://novartis.wd3.myworkdayjobs.com/x/verifyemail?token=abcdef1234567890", "",
            "Swiss Re Careers Switzerland", "career2.successfactors.eu")
        assert r is None

    def test_otp_mail_yields_the_code_not_the_logo_url(self):
        """The Swiss Re OTP mail's companyLogoServlet image was opened as an 'activation link'."""
        r = self._svc()._extract_verification_from_email(
            "Your One Time Password for Account Verification",
            "Swiss Re MyHR System <donotreply_careers@swissreservices.com>",
            "Your code is 482913. https://performancemanager.successfactors.eu/companyLogoServlet/?companyId=SwissRe", "",
            "Swiss Re Careers Switzerland", "career2.successfactors.eu")
        assert r and r["type"] == "otp" and r["value"] == "482913"

    def test_short_employer_name_matches_as_a_whole_word(self):
        r = self._svc()._extract_verification_from_email(
            "EY - verify your email", "EY Careers <noreply@ey.com>",
            "Verify: https://career5.successfactors.eu/verify?token=abcdef1234567890abc", "",
            "EY Switzerland Jobs", "career5.successfactors.eu")
        assert r and r["type"] == "link"


class TestPasswordsNeverStoredInLogs:
    def test_apply_log_is_redacted_on_write(self, db, test_user, job_opportunity):
        from app.models.database import JobApplication
        app = JobApplication(user_id=test_user.id, job_opportunity_id=job_opportunity.id, status="draft")
        app.auto_apply_log = '["  [4] typed: \'S3cret!Pass\' (Choose Password)", "  [2] typed: \'Rajeev\' (First Name)"]'
        db.add(app); db.commit()
        assert "S3cret!Pass" not in app.auto_apply_log
        assert "Rajeev" in app.auto_apply_log


def test_start_date_is_derived_from_the_notice_period():
    from agents.auto_apply_agent import _earliest_start_from_notice
    assert re.fullmatch(r"01\.\d{2}\.\d{4}", _earliest_start_from_notice("2 Months"))
    assert _earliest_start_from_notice(None) == ""


class TestPerApplicationBudgetScalesWithTheForm:
    """A fixed cap of 6 stopped every Workday application (8-15 pages, ~1 call each).
    The budget now follows progress; a portal that stops advancing still stops us fast."""

    def _orch(self):
        from agents.apply_engine.orchestrator import ApplyOrchestrator
        return ApplyOrchestrator.__new__(ApplyOrchestrator)

    def test_a_long_form_that_keeps_advancing_is_not_stopped(self):
        o = self._orch()
        # 14 calls in, the last page change was at call 13
        assert o.budget_verdict(14, 13) is None

    def test_calls_without_progress_stop_the_run(self):
        o = self._orch()
        assert o.budget_verdict(5, 2) is not None
        assert "without the form moving" in o.budget_verdict(5, 2)

    def test_hard_backstop_holds_even_with_progress(self):
        o = self._orch()
        assert o.budget_verdict(o.MAX_LLM_CALLS_PER_APP, o.MAX_LLM_CALLS_PER_APP) is not None

    def test_daily_cap_is_unchanged(self):
        from app.services import llm_budget
        assert llm_budget.DAILY_CALL_CAP == 200


class TestAPortalCannotBuyItselfMoreCalls:
    """Progress used to mean 'the page changed'. A portal oscillating between two
    pages changed page every step and reset the allowance each time, leaving only
    the 30-call backstop between it and the daily budget."""

    def test_oscillating_between_two_pages_is_not_progress(self):
        from agents.apply_engine.orchestrator import ApplyOrchestrator as O
        o = O.__new__(O)
        seen, calls, last_progress = set(), 0, 0
        stopped_at = None
        for step, sig in enumerate(["A", "B", "A", "B", "A", "B", "A", "B", "A", "B"]):
            if o.budget_verdict(calls, last_progress):
                stopped_at = step
                break
            calls += 1  # one call per page
            if O.is_new_page(sig, seen):
                last_progress = calls
        assert stopped_at is not None and stopped_at <= 6, f"oscillation ran {stopped_at} steps"

    def test_a_real_multi_page_form_keeps_its_allowance(self):
        from agents.apply_engine.orchestrator import ApplyOrchestrator as O
        o = O.__new__(O)
        seen, calls, last_progress = set(), 0, 0
        for sig in [f"page{i}" for i in range(15)]:
            assert o.budget_verdict(calls, last_progress) is None
            calls += 1
            if O.is_new_page(sig, seen):
                last_progress = calls


class _FakeEl:
    def __init__(self, q_label, own_label="", in_type="text"):
        self.q, self.own, self.type = q_label, own_label, in_type
        self.filled = None
        self.checked = False
    async def is_visible(self): return True
    async def evaluate(self, js, *a): return [self.q, self.own]
    async def get_attribute(self, name): return self.type if name == "type" else None
    async def fill(self, v): self.filled = v
    async def is_checked(self): return self.checked
    async def check(self): self.checked = True


class _FakePage:
    def __init__(self, el): self.el = el
    async def query_selector(self, sel): return self.el


def _filler():
    from agents.apply_engine.form_filler import FormFiller
    return FormFiller.__new__(FormFiller)


class TestTheModelCannotAnswerPersonalQuestions:
    """2026-11-29 batch: with gender unset, the form step answered it anyway —
    'profile gender is empty but Male inferred from salutation'. Enforced in code now."""

    async def test_model_gender_is_refused_when_the_profile_has_none(self):
        el = _FakeEl("What is your gender?")
        log = []
        ok = await _filler()._execute_action(_FakePage(el), {"action": "SELECT", "element_id": "14", "value": "Male"}, {}, log)
        assert ok is False
        assert any("refused model answer" in l for l in log)

    async def test_model_cannot_tick_a_salutation_the_profile_contradicts(self):
        el = _FakeEl("Anrede", own_label="Frau")
        log = []
        ok = await _filler()._execute_action(
            _FakePage(el), {"action": "CHECK", "element_id": "2", "value": "x"},
            {"portal_defaults": {"salutation": "Mr"}}, log)
        assert ok is False and el.checked is False

    async def test_matching_salutation_is_ticked(self):
        el = _FakeEl("Anrede", own_label="Herr")
        ok = await _filler()._execute_action(
            _FakePage(el), {"action": "CHECK", "element_id": "2", "value": "x"},
            {"portal_defaults": {"salutation": "Mr"}}, [])
        assert ok is True and el.checked is True

    async def test_non_personal_question_is_left_to_the_model(self):
        el = _FakeEl("Name der Stellenbörse", own_label="Weitere Job-Plattformen")
        ok = await _filler()._execute_action(_FakePage(el), {"action": "CHECK", "element_id": "20", "value": "x"}, {}, [])
        assert ok is True


class TestDateInputsAreSetNotTyped:
    async def test_date_input_gets_iso_value(self):
        """Bertschi: typing '1976-12-16' into a date field produced '61216-12-07'."""
        el = _FakeEl("Frühestmögliches Startdatum", in_type="date")
        ok = await _filler()._execute_action(_FakePage(el), {"action": "TYPE", "element_id": "11", "value": "01.02.2027"}, {}, [])
        assert ok is True and el.filled == "2027-02-01"


def test_conditional_country_question_is_not_residence():
    """EY: 'If yes, which country were you last assigned?' was mapped to residence."""
    assert targets_for_question("If yes, which country were you last assigned?", PROFILE) is None
    assert targets_for_question("Country", PROFILE) == ["Switzerland"]


def test_work_authorisation_citizenship_is_not_a_personal_question():
    """'Work Authorization / Citizenship*' asks for permit status; refusing the model's answer broke a real form."""
    from app.services.portal_answers import is_personal_question
    assert not is_personal_question("Work Authorization / Citizenship*")
    assert is_personal_question("Citizenship")


def test_alumni_question_uses_previously_employed():
    """EY asks 'Are you an EY Alumni?' — the same fact as 'previously employed here'."""
    assert targets_for_question("Are you an EY Alumni?", PROFILE) == ["no"]
    assert targets_for_question("If Yes Which Country Were You Last Assigned to?", PROFILE) is None


def test_ey_work_permit_wording_is_answered():
    """EY asks 'Do you need work permit to work in the country you are applying to?' (no 'a')."""
    assert targets_for_question("Do you need work permit to work in the country you are applying to?", PROFILE) == ["no"]


def test_identity_and_permit_come_from_the_profile():
    """EY stopped on gender and 'need a work permit' although the user had given
    both; the agent read a separate settings screen instead of the profile."""
    from app.services.portal_answers import permit_facts_from_work_auth
    facts = permit_facts_from_work_auth("C")
    ad = {"gender": "Male", "salutation": "Mr", "portal_defaults": facts}
    assert targets_for_question("What is your gender?", ad) == ["Male"]
    assert targets_for_question("Anrede", ad) == ["Mr"]
    assert targets_for_question("Do you need work permit to work in the country you are applying to?", ad) == ["no"]
    assert permit_facts_from_work_auth("unclear text") == {}


def test_data_retention_is_a_standing_profile_answer():
    """Brack.Alltron requires a keep/delete choice; the user answers it once in the profile."""
    opts = ["Ich bin damit einverstanden, dass meine Daten auch über eine konkrete Stellenbesetzung hinaus gespeichert werden.",
            "Ich möchte, dass meine Daten nach dem aktuellen Bewerbungsverfahren gelöscht werden."]
    t = targets_for_question("Bitte eine Auswahl zur Dateifreigabe treffen", {"data_retention": "delete"})
    assert choose_option(t, opts) == 1
    assert targets_for_question("Bitte eine Auswahl zur Dateifreigabe treffen", {}) is None


def test_linkedin_maps_to_a_truthful_referral_option():
    assert choose_option(["LinkedIn"], ["Career Fair", "Social Media", "Employee Referral"]) == 1
    assert choose_option(["LinkedIn"], ["Career Fair", "Employee Referral"]) is None


class TestWorkHistoryOnlyFromTheProfile:
    """Swiss Re, 2026-11-29: the form step typed 'Swiss Re' as the candidate's
    employer and the role being applied for as their job title."""

    WH = [{"title": "Founder & Head of Product & AI Architecture", "company": "Kennmi", "dates": "2024 - Present"}]

    async def test_target_employer_as_my_employer_is_refused(self):
        el = _FakeEl("Current employer")
        log = []
        ok = await _filler()._execute_action(_FakePage(el), {"action": "TYPE", "element_id": "11", "value": "Swiss Re"},
                                             {"work_history": self.WH}, log)
        assert ok is False and any("work-history employer" in l for l in log)

    async def test_target_role_as_my_title_is_refused(self):
        el = _FakeEl("Job/Functional Title")
        ok = await _filler()._execute_action(_FakePage(el), {"action": "TYPE", "element_id": "12",
                                             "value": "Senior Digital & Technology Risk Manager"}, {"work_history": self.WH}, [])
        assert ok is False

    def test_real_history_and_availability_dates_are_allowed(self):
        from app.services.portal_answers import history_field_kind, history_value_supported
        assert history_value_supported("employer", "Kennmi", self.WH)
        assert history_value_supported("date", "01/2024", self.WH)
        assert history_field_kind("Earliest start date") is None


async def test_list_shaped_model_output_does_not_crash_the_run():
    """EY #5: the model returned a JSON list and the run died with
    "'list' object has no attribute 'get'"."""
    from agents.apply_engine.form_filler import FormFiller
    f = FormFiller.__new__(FormFiller)
    async def fake_survey(*a, **k):
        return [{"action": "SKIP", "element_id": ""}]
    f._survey = fake_survey
    f.fields_to_context_string = lambda fields: ""
    class _A: fields = []
    class _P: url = "https://x"
    res = await f.fill_step(_P(), _A(), {}, [], skip_navigation=True)
    assert res["filled"] == 0


# ── Portal probe progress (2026-11-30 loop banner) ───────────────────────────

def _states(*names):
    from agents.apply_engine.page_analyst import PageState
    return [PageState(n) for n in names]


def test_the_probe_stops_a_portal_that_oscillates_through_an_overlay():
    """job-room #33: login, login, overlay, login, login — never twice in a row
    at the moment of the overlay, so the old guard let the 6th identical prompt
    reach the budget's loop detector. It must stop before 6 calls."""
    from agents.auto_apply_agent import probe_progress_verdict
    history, stopped_at = [], None
    for i, st in enumerate(_states("login", "login", "overlay", "login", "login", "unknown"), 1):
        if probe_progress_verdict(history, st, [{"label": "Email"}]):
            stopped_at = i
            break
    assert stopped_at is not None and stopped_at <= 4, stopped_at


def test_login_and_register_count_as_one_bucket():
    from agents.auto_apply_agent import probe_progress_verdict
    history = []
    verdicts = [probe_progress_verdict(history, st, []) for st in _states("login", "register", "login")]
    assert verdicts[-1], verdicts


def test_a_progressing_portal_is_not_stopped():
    from agents.auto_apply_agent import probe_progress_verdict
    history = []
    for st in _states("job_description", "login", "email_verify", "form_step"):
        assert probe_progress_verdict(history, st, []) is None


def test_a_missing_page_is_recognised():
    """LinkedIn #23 'Page Not Found' cost three model calls."""
    from agents.auto_apply_agent import looks_like_missing_page
    assert looks_like_missing_page("", "Page Not Found")
    assert looks_like_missing_page("Diese Stelle ist nicht mehr verfügbar", "")
    assert not looks_like_missing_page("Apply now for Senior Engineer", "Job Description")


def test_every_page_state_has_a_probe_branch():
    """§0.7 rule 2: a state without a branch silently re-sends the same prompt."""
    import pathlib
    from agents.apply_engine.page_analyst import PageState
    src = pathlib.Path(__file__).parent.parent.joinpath("agents", "auto_apply_agent.py").read_text(encoding="utf-8")
    probe = src[src.index("async def probe_and_prepare_portal"):]
    for st in PageState:
        assert f"PageState.{st.name}" in probe, f"probe has no branch for {st.name}"


def test_returning_to_the_posting_three_times_is_stuck():
    """Bavarian Nordic (2026-12-01): 'Apply' opened LinkedIn's external tab, the
    probe stayed on the posting, and clicked Apply five times."""
    from agents.auto_apply_agent import probe_progress_verdict
    history, stopped_at = [], None
    for i, st in enumerate(_states("job_description", "job_description", "job_description", "job_description"), 1):
        if probe_progress_verdict(history, st, [{"label": f"x{i}"}] * i):
            stopped_at = i
            break
    assert stopped_at == 3


def test_the_probe_follows_a_new_tab():
    from types import SimpleNamespace as NS
    from agents.auto_apply_agent import newest_tab
    first = NS(url="https://www.linkedin.com/jobs/view/1/", is_closed=lambda: False)
    second = NS(url="https://careers.example.com/apply/1", is_closed=lambda: False)
    ctx = NS(pages=[first, second]); first.context = ctx; second.context = ctx
    log = []
    assert newest_tab(first, log) is second and "Following the new tab" in log[0]
    assert newest_tab(second) is second


def test_the_probe_claims_ready_only_after_reaching_a_form():
    import pathlib
    src = pathlib.Path(__file__).parent.parent.joinpath("agents", "auto_apply_agent.py").read_text(encoding="utf-8")
    probe = src[src.index("async def probe_and_prepare_portal"):]
    assert probe.count('portal_mode = "auto_apply:full"') == 1, "only the form-reached branch may claim Ready"
    assert 'issue_code = "probe_inconclusive"' in probe


def test_linkedin_external_apply_reveals_the_employer_url():
    from agents.auto_apply_agent import linkedin_offsite_destination as d
    assert d("https://www.linkedin.com/jobs/view/externalApply/4496294230?url=https%3A%2F%2Fjobs.bavarian-nordic.com%2Fjob%2F123&urlHash=x") \
        == "https://jobs.bavarian-nordic.com/job/123"
    assert d("https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fcareers.example.ch%2Fapply") == "https://careers.example.ch/apply"
    assert d("https://www.linkedin.com/jobs/view/4496294230/") is None
    assert d("https://www.linkedin.com/jobs/view/externalApply/1?url=https%3A%2F%2Fwww.linkedin.com%2Ffeed") is None
    assert d("https://evil.example.com/externalApply?url=https%3A%2F%2Fx.ch") is None

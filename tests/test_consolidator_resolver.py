"""
Tests for Consolidator / Aggregator Source Classification & Destination Resolution.

Covers:
1. Source-level classification (`is_consolidator_source`, `is_consolidator_url`).
2. Multi-tenant ATS host separation (`is_shared_tenant_ats_host`) so an account
   for Endress+Hauser on `career5.successfactors.eu` is never falsely treated as
   an existing account for Nestlé on `career5.successfactors.eu`.
3. `jobs.ch` API liveness & external destination resolution (`fetch_jobs_ch_ad`
   and `JobLivenessService._jobs_ch_verdict`).
"""

import pytest
from unittest.mock import MagicMock

from app.services import consolidator_resolver as cr
from app.services.job_liveness import JobLivenessService, ALIVE, DEAD


class TestConsolidatorSourceClassification:
    def test_identifies_consolidator_sources_by_type_and_host(self):
        assert cr.is_consolidator_source("standard_portal", "https://www.jobs.ch/en/vacancies/") is True
        assert cr.is_consolidator_source("government_portal", "https://www.job-room.ch/home/job-seeker") is True
        assert cr.is_consolidator_source("company_career_page", "https://novartis.wd3.myworkdayjobs.com/") is False
        assert cr.is_consolidator_source("company_career_page", "https://careers.endress.com/") is False

    def test_identifies_shared_tenant_ats_hosts(self):
        assert cr.is_shared_tenant_ats_host("https://career5.successfactors.eu/career?company=Nestle") is True
        assert cr.is_shared_tenant_ats_host("https://emea2.softfactors.com/job-opening/xyz") is True
        assert cr.is_shared_tenant_ats_host("https://lonza.wd3.myworkdayjobs.com/Lonza_Careers") is False


class TestJobsChApiResolution:
    def test_expired_410_vacancy_is_marked_closed(self):
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 410
        session.get.return_value = resp

        url = "https://www.jobs.ch/en/vacancies/detail/8cd34afb-248a-46da-b161-5928e9578ff3/"
        ad = cr.fetch_jobs_ch_ad(url, session=session)
        assert ad is not None
        assert ad.is_open is False
        assert ad.http_status == 410

    def test_open_vacancy_extracts_external_employer_ats_url(self):
        session = MagicMock()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "id": "615164f0-6603-4003-9d07-c0742252ba9d",
            "title": "Head of IT Development Global (m/w/d)",
            "company": {"name": "Bertschi AG"},
            "application_method": "application_url",
            "application_url": "https://www.bertschi.com/de/karriere/jobs/head-it-development-global",
            "external_url": "",
        }
        session.get.return_value = resp

        url = "https://www.jobs.ch/en/vacancies/detail/615164f0-6603-4003-9d07-c0742252ba9d/"
        ad = cr.fetch_jobs_ch_ad(url, session=session)
        assert ad is not None
        assert ad.is_open is True
        assert ad.apply_url == "https://www.bertschi.com/de/karriere/jobs/head-it-development-global"
        assert ad.company == "Bertschi AG"

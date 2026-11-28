"""Connector tests: real API shapes, mapping, dedupe and the safety rails."""
from __future__ import annotations

import json

import pytest

from app.connectors.forms import FORM_SPEC, GoogleFormNormalizer, cv_subset, validate_intake
from app.connectors.http import HttpTransport
from app.connectors.jobs import (
    AdzunaSource, DemoJobSource, JoobleSource, normalize_adzuna, normalize_jooble, to_job,
)
from app.connectors.mail import LocalMail
from app.connectors.sheets import LocalSheets
from app.core.errors import PermanentError, RetryableError
from tests.helpers import load_fixture


class FakeTransport(HttpTransport):
    """Records requests and replays canned responses — no network in tests."""

    def __init__(self, responses):
        super().__init__()
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if not self.responses:
            return {}
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class TestFormSpec:
    def test_spec_covers_every_required_intake_field(self):
        keys = {f.key for f in FORM_SPEC}
        required = {"full_name", "email", "phone", "location", "work_history", "skills",
                    "certifications", "availability", "schedule_constraints", "transport",
                    "languages", "barriers", "accommodations", "preferred_job_types",
                    "salary_expectation", "consent_share_cv"}
        assert required <= keys

    def test_cv_subset_is_flagged_and_non_confidential(self):
        subset = {f.key for f in cv_subset()}
        assert {"full_name", "skills", "certifications", "availability",
                "languages", "work_history"} <= subset
        assert "barriers" not in subset        # confidential
        assert "consent_share_cv" not in subset

    def test_consent_field_is_required(self):
        consent = next(f for f in FORM_SPEC if f.key == "consent_share_cv")
        assert consent.required and consent.consent

    def test_google_form_payload_is_api_shaped(self):
        from app.connectors.forms import google_form_payload
        payload = google_form_payload()
        assert payload["info"]["title"].startswith("Job Placement Assistant")
        items = payload["items"]
        assert any("pageBreakItem" in i for i in items)
        questions = [i for i in items if "questionItem" in i]
        assert len(questions) == len(FORM_SPEC)
        assert all(q["questionItem"]["question"]["questionId"] for q in questions)


class TestFormNormalisation:
    def test_real_api_shape(self):
        norm = GoogleFormNormalizer()
        out = norm.normalize_submission(load_fixture("form_submission"))
        assert out["full_name"] == "Amara Okafor"
        assert out["email"] == "amara.okafor@example.test"
        assert out["consent_share_cv"] is True
        assert out["max_commute_minutes"] == 45
        assert set(out["_flags"]) == set()

    def test_label_keyed_shape(self):
        norm = GoogleFormNormalizer()
        out = norm.normalize_submission({
            "Full name": "Jo Bloggs", "Email address": "jo@x.test",
            "Phone number": "07700900123", "Town / city you live in": "Leeds",
            "Skills (comma separated)": "packing",
        })
        assert out["full_name"] == "Jo Bloggs"
        assert out["skills"] == "packing"

    def test_unmapped_question_is_reported_not_dropped(self):
        norm = GoogleFormNormalizer()
        out = norm.normalize_submission({"answers": {
            "q_full_name": {"textAnswers": {"answers": [{"value": "X"}]}},
            "some-new-question": {"textAnswers": {"answers": [{"value": "Y"}]}},
        }})
        assert out["_flags"] and "unmapped_question" in out["_flags"][0]
        assert out["_unmapped"]["some-new-question"] == "Y"

    def test_validation_requires_consent_answer(self):
        norm = GoogleFormNormalizer()
        answers = norm.normalize_submission(load_fixture("form_submission"))
        answers.pop("consent_share_cv")
        ok, errors, _ = validate_intake(answers)
        assert not ok
        assert any("consent" in e.lower() for e in errors)

    def test_validation_accepts_declined_consent(self):
        norm = GoogleFormNormalizer()
        answers = norm.normalize_submission(load_fixture("form_submission"))
        answers["consent_share_cv"] = False
        ok, errors, _ = validate_intake(answers)
        assert ok, errors


class TestAdzuna:
    def test_queries_the_expected_endpoint_and_maps_fields(self):
        transport = FakeTransport([{"results": [{
            "id": "12345",
            "title": "Warehouse Operative",
            "company": {"display_name": "Bright Logistics"},
            "location": {"area": ["Yorkshire", "Leeds"], "display_name": "Leeds",
                         "latitude": 53.8, "longitude": -1.55, "postcode": "LS10"},
            "description": "<p>Picking and packing. Forklift essential.</p>",
            "redirect_url": "https://adzuna.test/12345",
            "salary_min": 24000, "salary_max": 27000,
            "contract_time": "full_time", "created": "2026-11-20T00:00:00Z",
        }]}])
        src = AdzunaSource(app_id="id", app_key="key",
                           base_url="https://api.adzuna.com/v1/api/jobs",
                           country="gb", transport=transport)
        raw = src.search({"what": "warehouse", "where": "Leeds", "max_days_old": 21})
        assert len(raw) == 1
        method, url, kw = transport.calls[0]
        assert method == "GET"
        assert "/gb/search/1" in url
        assert kw["params"]["app_id"] == "id"
        assert kw["params"]["what"] == "warehouse"

        job = to_job(normalize_adzuna(raw[0]))
        assert job.employer_name == "Bright Logistics"
        assert job.location_city == "leeds"
        assert "<p>" not in job.description
        assert "forklift" in job.required_certifications
        assert job.salary_mid == 25500

    def test_missing_credentials_is_permanent(self):
        with pytest.raises(PermanentError):
            AdzunaSource(app_id="", app_key="", base_url="x")


class TestJooble:
    def test_posts_to_key_endpoint_and_maps_fields(self):
        transport = FakeTransport([{"jobs": [{
            "id": "987", "title": "Night Warehouse Operative",
            "company": "Bright Logistics", "location": "Leeds LS10",
            "snippet": "Night shift picking and packing. Fork lift preferred.",
            "salary": "£12.50 per hour", "type": "Full-time",
            "link": "https://jooble.test/987", "updated": "2026-11-24T10:20:00",
        }]}])
        src = JoobleSource(api_key="secret", transport=transport)
        raw = src.search({"what": "warehouse", "where": "Leeds"})
        method, url, kw = transport.calls[0]
        assert method == "POST" and url.endswith("/secret")
        assert kw["json_body"]["keywords"] == "warehouse"

        job = to_job(normalize_jooble(raw[0]))
        assert job.employer_name == "Bright Logistics"
        assert job.salary_min == 24000            # hourly -> annualised
        assert job.required_certifications == []  # "preferred" is not "required"
        assert job.preferred_certifications == ["forklift"]

    def test_missing_key_is_permanent(self):
        with pytest.raises(PermanentError):
            JoobleSource(api_key="")


class TestCrossSourceDedupeFromApis:
    def test_adzuna_and_jooble_vacancy_collapses(self, ctx):
        adzuna = to_job(normalize_adzuna({
            "id": "1", "title": "Warehouse Operative (Nights)",
            "company": {"display_name": "Bright Logistics"},
            "location": {"area": ["Yorkshire", "Leeds"], "display_name": "Leeds",
                         "latitude": 53.8, "longitude": -1.55},
            "description": "Night shift. Picking and packing, stock control.",
            "salary_min": 24000, "salary_max": 27000, "contract_time": "full_time"}))
        jooble = to_job(normalize_jooble({
            "id": "2", "title": "Warehouse Operative - Nights",
            "company": "Bright Logistics", "location": "Leeds LS10",
            "snippet": "Night shift picking, packing, stock control.",
            "salary": "£12.50 per hour", "type": "Full-time"}))
        from app.connectors.jobs import DedupeConfig, dedupe
        unique, report = dedupe([adzuna, jooble], DedupeConfig())
        assert report["merged"] == 1 and len(unique) == 1
        # provenance survives into the CRM
        saved = ctx.crm.upsert_job(unique[0])
        assert set(saved.sources) == {"adzuna", "jooble"}
        assert saved.source_ids == {"adzuna": "1", "jooble": "2"}


class TestSheetsProjection:
    def test_refuses_non_derived_writes(self, tmp_path):
        sheets = LocalSheets(tmp_path / "sheets")
        with pytest.raises(PermanentError):
            sheets.sync_tab("Clients", ["A"], [{"A": 1}], derived=False)

    def test_rewrites_tab_and_reports_change(self, tmp_path):
        sheets = LocalSheets(tmp_path / "sheets")
        first = sheets.sync_tab("Clients", ["A", "B"], [{"A": 1, "B": 2}])
        second = sheets.sync_tab("Clients", ["A", "B"], [{"A": 1, "B": 2}])
        assert first["changed"] is True and second["changed"] is False
        assert sheets.read_tab("Clients")[0]["A"] == 1

    def test_stale_rows_are_removed(self, tmp_path):
        sheets = LocalSheets(tmp_path / "sheets")
        sheets.sync_tab("Clients", ["A"], [{"A": 1}, {"A": 2}])
        sheets.sync_tab("Clients", ["A"], [{"A": 1}])
        assert len(sheets.read_tab("Clients")) == 1


class TestMailConnector:
    def test_drafts_are_written_separately_from_sent(self, tmp_path):
        mail = LocalMail(tmp_path / "mail")
        mail.send(to="e@x.test", subject="Employer", body="hi", draft=True)
        mail.send(to="c@x.test", subject="Client", body="hi", draft=False)
        assert len(list((tmp_path / "mail" / "drafts").glob("*.eml"))) == 1
        assert len(list((tmp_path / "mail" / "sent").glob("*.eml"))) == 1

    def test_attachments_are_embedded(self, tmp_path):
        pdf = tmp_path / "cv.pdf"
        pdf.write_bytes(b"%PDF-1.4 test")
        mail = LocalMail(tmp_path / "mail")
        rec = mail.send(to="e@x.test", subject="CV", body="hi", attachments=[str(pdf)],
                        draft=False)
        from email import message_from_bytes, policy
        msg = message_from_bytes(open(rec["path"], "rb").read(), policy=policy.default)
        assert [p.get_filename() for p in msg.walk() if p.get_filename()] == ["cv.pdf"]

    def test_missing_attachment_fails_loudly(self, tmp_path):
        mail = LocalMail(tmp_path / "mail")
        with pytest.raises(PermanentError):
            mail.send(to="e@x.test", subject="x", body="y",
                      attachments=[str(tmp_path / "nope.pdf")])


class TestHttpTransportErrors:
    def test_5xx_is_retryable_and_4xx_is_permanent(self):
        # use a real transport so the status-code mapping is exercised
        transport = HttpTransport()

        class Resp:
            def __init__(self, code, text=""):
                self.status_code, self.text = code, text

        transport._client = type("C", (), {
            "request": staticmethod(lambda *a, **k: Resp(503, "unavailable")),
            "close": staticmethod(lambda: None)})()
        with pytest.raises(RetryableError):
            transport.get("https://x.test/a")

        transport._client = type("C", (), {
            "request": staticmethod(lambda *a, **k: Resp(400, "bad request")),
            "close": staticmethod(lambda: None)})()
        with pytest.raises(PermanentError):
            transport.get("https://x.test/b")

"""Canonical model + normalisation tests (the foundation of idempotency)."""
from __future__ import annotations

import pytest

from app.core.models import (
    Client, WorkHistoryEntry, build_dedupe_key, normalize_email, normalize_phone,
    normalize_text, parse_bool, parse_csv, parse_int, stable_hash, title_key,
)


class TestNormalisation:
    @pytest.mark.parametrize("raw,expected", [
        ("  Amara@Example.TEST ", "amara@example.test"),
        ("a@b.co.uk", "a@b.co.uk"),
        ("", ""),
    ])
    def test_email(self, raw, expected):
        assert normalize_email(raw) == expected

    @pytest.mark.parametrize("raw,expected", [
        ("07700 900421", "447700900421"),
        ("+44 7700 900421", "447700900421"),
        ("0044 7700 900421", "447700900421"),
        ("", ""),
    ])
    def test_phone(self, raw, expected):
        assert normalize_phone(raw) == expected

    def test_phone_variants_are_one_person(self):
        """The same human typing their number three ways must dedupe to one key."""
        keys = {build_dedupe_key("x@y.com", n) for n in
                ["07700 900421", "+447700900421", "0044 7700 900421"]}
        assert len(keys) == 1

    @pytest.mark.parametrize("raw,expected", [
        ("Yes, I agree", True), ("yes", True), ("TRUE", True), ("on", True),
        ("No, not yet", False), ("no", False), ("", False),
        ("I do not agree", False), ("declined", False),
    ])
    def test_consent_parsing(self, raw, expected):
        assert parse_bool(raw) is expected

    def test_csv(self):
        assert parse_csv("forklift, Excel; customer service|team leader") == [
            "forklift", "excel", "customer service", "team leader"]
        assert parse_csv(["a", "A", "b"]) == ["a", "b"]
        assert parse_csv(None) == []

    def test_int(self):
        assert parse_int("£24,000") == 24000
        assert parse_int("about 30 minutes") == 30
        assert parse_int("", 7) == 7

    def test_title_key_strips_noise(self):
        variants = ["Warehouse Operative (Nights)", "warehouse operative - nights",
                    "Warehouse Operative [Nights]", "senior warehouse operative"]
        keys = {title_key(v) for v in variants}
        assert keys == {"warehouse operative"}

    def test_stable_hash_is_order_and_case_insensitive(self):
        assert stable_hash("A", "b") == stable_hash("a", "B")


class TestWorkHistory:
    @pytest.mark.parametrize("line,title,employer,start,end", [
        ("Warehouse Operative | Bright Logistics | 2019-2023 | Picked orders",
         "Warehouse Operative", "Bright Logistics", "2019", "2023"),
        ("Picker | Ace Ltd | 2020 - present | Packed things",
         "Picker", "Ace Ltd", "2020", "present"),
        ("Care Assistant at Riverside (2018-2020) Personal care",
         "Care Assistant", "Riverside", "2018", "2020"),
    ])
    def test_structured_lines(self, line, title, employer, start, end):
        entry = WorkHistoryEntry.from_form_line(line)
        assert (entry.job_title, entry.employer, entry.start, entry.end) == (
            title, employer, start, end)

    def test_unstructured_text_is_never_dropped(self):
        entry = WorkHistoryEntry.from_form_line("Did lots of warehouse work")
        assert entry.duties == "Did lots of warehouse work"


class TestClient:
    def test_client_id_and_code_survive_round_trip(self):
        c = Client.from_form({"full_name": "A B", "email": "a@b.co"},
                             client_id="cl_1", client_code="JP-AB-0001")
        again = Client.from_dict(c.to_dict())
        assert again.client_id == "cl_1" and again.client_code == "JP-AB-0001"

    def test_cv_fingerprint_tracks_only_cv_relevant_fields(self):
        base = {"full_name": "A B", "email": "a@b.co", "skills": "packing",
                "work_history": "Picker | X | 2020-2021 | Picked"}
        c1 = Client.from_form(base, client_id="cl_1", client_code="JP-1")
        c2 = Client.from_form({**base, "skills": "packing, forklift"},
                              client_id="cl_1", client_code="JP-1")
        assert c1.cv_fingerprint != c2.cv_fingerprint

        a = Client.from_form({**base, "barriers": "caring duties"},
                             client_id="cl_1", client_code="JP-1")
        b = Client.from_form({**base, "barriers": ""},
                             client_id="cl_1", client_code="JP-1")
        # barriers are confidential and never appear on the CV -> no regeneration
        assert a.cv_fingerprint == b.cv_fingerprint

    def test_first_name(self):
        c = Client.from_form({"full_name": "Amara Okafor"}, client_id="x", client_code="y")
        assert c.first_name == "Amara"

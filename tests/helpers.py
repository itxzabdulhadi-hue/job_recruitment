"""Shared test fixtures: an isolated offline AppContext per test."""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, Iterator

import pytest

from app.core.config import REPO_ROOT, load
from app.core.context import AppContext, build_context
from app.core.models import Client
from app.flows.orchestrator import Orchestrator

FIXTURES = REPO_ROOT / "tests" / "fixtures"


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


@pytest.fixture()
def ctx() -> Iterator[AppContext]:
    tmp = Path(tempfile.mkdtemp(prefix="jpa-test-"))
    try:
        context = build_context(load(), offline=True, data_dir=tmp,
                                audit_path=tmp / "audit.jsonl",
                                db_path=tmp / "state.sqlite3")
        yield context
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture()
def orch(ctx: AppContext) -> Orchestrator:
    return Orchestrator(ctx)


@pytest.fixture()
def client(ctx: AppContext) -> Client:
    """A fully-consented client built straight from the intake fixture."""
    answers = ctx.forms.normalize_submission(load_fixture("form_submission"))
    c = Client.from_form(answers, client_id="cl_test", client_code="JP-TS-0001")
    c.dedupe_key = f"email:{c.email_normalized}"
    return ctx.crm.upsert_client(c)

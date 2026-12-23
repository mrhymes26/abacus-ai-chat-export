"""
Regression tests for backup completeness and integrity: listing limits, listing errors,
secret redaction and conversation-ID safety. A fake SDK client stands in for Abacus.AI.

Usage: python -m pytest backend/tests
"""
from __future__ import annotations

import json
import sys
import types

import pytest

from app import security
from app.abacus_client import AbacusService
from app.backup_engine import run_backup_job
from app.database import Database
from app.exporters import write_json
from app.models import ExportRequest

LONG_KEY = "s2_0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def clean_secrets():
    security._SECRET_VALUES.clear()
    yield
    security._SECRET_VALUES.clear()


class FakeClient:
    """Mirrors the signatures of abacusai 1.4 for deployment conversations."""

    def __init__(self, total=3, cap=None, projects=0, list_error=None, detail_errors=(), foreign_id=False):
        self.total, self.cap, self.projects = total, cap, projects
        self.list_error, self.detail_errors, self.foreign_id = list_error, list(detail_errors), foreign_id
        self.detail_calls = []

    def list_projects(self, limit: int = 100, start_after_id: str = None):
        ids = [f"p{n}" for n in range(self.projects)]
        start = ids.index(start_after_id) + 1 if start_after_id else 0
        return [{"project_id": pid} for pid in ids[start : start + limit]]

    def list_deployments(self, project_id: str):
        return [{"deployment_id": f"dep-{project_id}"}]

    def list_deployment_conversations(
        self, deployment_id: str = None, external_application_id: str = None, conversation_type: str = None,
        limit: int = None, include_org_level_conversations: bool = False,
    ):
        if self.list_error:
            raise self.list_error
        count = min(self.total, limit or 600, self.cap or 10**9)
        return [{"deployment_conversation_id": f"c{n}"} for n in range(count)]

    def get_deployment_conversation(
        self, deployment_conversation_id: str = None, external_session_id: str = None, deployment_id: str = None,
        limit: int = None, include_all_versions: bool = False,
    ):
        self.detail_calls.append(
            {"id": deployment_conversation_id, "deployment_id": deployment_id, "limit": limit}
        )
        if self.detail_errors:
            raise self.detail_errors.pop(0)
        returned = "someone-else" if self.foreign_id else deployment_conversation_id
        return {"deployment_conversation_id": returned, "history": [{"role": "user", "text": "hi"}]}


def service_with(client) -> AbacusService:
    service = AbacusService()
    service._client = client
    return service


def run_job(tmp_path, client, deployment_ids=("dep-1",), types_=("deployment_conversation",)):
    db = Database(tmp_path / "app.db")
    db.init()
    request = ExportRequest(
        mode="all", types=list(types_), formats=["json"], deployment_ids=list(deployment_ids), zip=False
    )
    db.create_job("job-1", request.model_dump(mode="json"))
    run_backup_job("job-1", request, service_with(client), tmp_path)
    job = db.get_job("job-1")
    manifest = json.loads(next((tmp_path / "backups").glob("*/manifest.json")).read_text(encoding="utf-8"))
    return job, manifest


def scoped_listing(client):
    return service_with(client).list_all_chats(include_ai_chat=False, deployment_ids=["dep-1"])


# BUG-01


def test_listing_goes_past_the_default_limit():
    assert len(scoped_listing(FakeClient(total=1500))) == 1500


def test_capped_listing_is_reported(tmp_path):
    job, manifest = run_job(tmp_path, FakeClient(total=1500, cap=600))
    assert job["progress"]["total"] == 600
    assert job["status"] == "failed"
    assert manifest["listing_incomplete"] is True
    assert any("Obergrenze" in line for line in manifest["errors"])


def test_all_projects_are_discovered():
    service = service_with(FakeClient(projects=250))
    assert len(service.discover_conversation_scopes()) == 250


# BUG-02


def test_listing_error_fails_the_job_and_keeps_the_backup(tmp_path):
    job, manifest = run_job(tmp_path, FakeClient(list_error=RuntimeError("503 Service Unavailable")))
    assert job["status"] == "failed"
    assert any("503" in line for line in job["errors"])
    assert any("503" in line for line in manifest["errors"])
    assert manifest["listing_incomplete"] is True
    assert job["result"]["download_url"]


def test_method_missing_in_the_sdk_is_a_warning_not_a_failure(tmp_path):
    job, manifest = run_job(tmp_path, FakeClient(), types_=("ai_chat", "deployment_conversation"))
    assert job["status"] == "completed"
    assert manifest["listing_incomplete"] is False
    assert any("list_chat_sessions" in line for line in manifest["warnings"])


def test_complete_listing_still_completes(tmp_path):
    job, manifest = run_job(tmp_path, FakeClient(total=3))
    assert job["status"] == "completed" and not job["errors"]
    assert manifest["counts"]["processed"] == 3


# BUG-03


def fake_sdk(monkeypatch, valid_key):
    class ApiClient(FakeClient):
        def __init__(self, api_key):
            super().__init__()
            self.api_key = api_key

        def suggest_abacus_apis(self, query: str, verbosity: int = 1, limit: int = 5):
            if self.api_key != valid_key:
                raise RuntimeError(f"invalid api key {self.api_key}")
            return []

    monkeypatch.setitem(sys.modules, "abacusai", types.SimpleNamespace(ApiClient=ApiClient))
    monkeypatch.delenv("ABACUS_API_KEY", raising=False)


def written(tmp_path, data):
    return json.loads(write_json(tmp_path / "out.json", data).read_text(encoding="utf-8"))


@pytest.mark.parametrize("junk", ["er", "user", "rejected-but-long-enough-value-123"])
def test_rejected_value_is_not_redacted_afterwards(monkeypatch, tmp_path, junk):
    fake_sdk(monkeypatch, LONG_KEY)
    with pytest.raises(Exception):
        AbacusService().connect_with_fallback(api_key=junk)
    data = {"role": "user", "text": f"Der Server meldet einen Fehler. {junk}"}
    assert written(tmp_path, data) == data


def test_rejected_key_is_not_echoed_in_the_error(monkeypatch):
    fake_sdk(monkeypatch, "another-valid-key-000000000000")
    with pytest.raises(Exception) as caught:
        AbacusService().connect_with_fallback(api_key=LONG_KEY)
    assert LONG_KEY not in security.safe_error(caught.value)


def test_accepted_key_is_redacted(monkeypatch, tmp_path):
    fake_sdk(monkeypatch, LONG_KEY)
    AbacusService().connect_with_fallback(api_key=LONG_KEY)
    assert written(tmp_path, {"text": f"key={LONG_KEY}"}) == {"text": "key=[REDACTED_SECRET]"}


def test_short_values_are_never_registered(tmp_path):
    security.register_secret("er")
    assert written(tmp_path, {"text": "Fehler"}) == {"text": "Fehler"}


def test_manifest_counts_redactions(tmp_path):
    security.register_secret("user-conversation-secret-value")

    class Client(FakeClient):
        def get_deployment_conversation(self, deployment_conversation_id: str = None, limit: int = None):
            return {"deployment_conversation_id": deployment_conversation_id, "text": "user-conversation-secret-value"}

    _, manifest = run_job(tmp_path, Client(total=1))
    assert manifest["redactions"] >= 1


# BUG-04


def first_item(client):
    return scoped_listing(client)[0]


@pytest.mark.parametrize("error", [TimeoutError("timed out"), RuntimeError("502 Bad Gateway")])
def test_transient_error_never_drops_the_conversation_id(error):
    client = FakeClient(detail_errors=[error] * 10)
    item = first_item(client)
    with pytest.raises(type(error)):
        service_with(client).get_chat_detail(item)
    assert [call["id"] for call in client.detail_calls] == ["c0"]


def test_rejected_option_retries_with_the_id():
    error = RuntimeError("limit too large")
    error.http_status = 400
    client = FakeClient(detail_errors=[error] * 2)
    item = first_item(client)
    assert service_with(client).get_chat_detail(item)["deployment_conversation_id"] == "c0"
    assert all(call["id"] == "c0" for call in client.detail_calls)


def test_method_without_id_parameter_is_not_called():
    calls = []

    class Client(FakeClient):
        def get_deployment_conversation(self, deployment_id: str = None, limit: int = None):
            calls.append(deployment_id)
            return {}

    client = Client()
    with pytest.raises(TypeError):
        service_with(client).get_chat_detail(first_item(client))
    assert calls == []


def test_foreign_conversation_is_rejected_and_counted_as_failed(tmp_path):
    job, manifest = run_job(tmp_path, FakeClient(total=1, foreign_id=True))
    assert job["progress"]["failed"] == 1
    assert "someone-else" not in json.dumps(manifest["items"][0]["export_stats"])
    exported = next((tmp_path / "backups").glob("*/deployment_conversations/*.json")).read_text(encoding="utf-8")
    assert "someone-else" not in exported

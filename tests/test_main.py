import asyncio

import pytest
from fastapi.testclient import TestClient

import main

ROW = {
    **{field: "" for field in main.FIELDS},
    "Company": "Acme",
    "Website": "https://acme.test",
    "Maps URL": "https://maps.test/1",
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_FILE", tmp_path / "contacts.csv")
    monkeypatch.setattr(main, "CFG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(main.engine, "_seen_urls", set())
    main.log_handler.buffer.clear()
    with TestClient(main.app) as test_client:
        yield test_client


class FakeResponse:
    def __init__(self, status, payload=None):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.calls = 0

    def post(self, *args, **kwargs):
        response = self.responses[self.calls]
        self.calls += 1
        return response


def test_index_and_static_assets(client):
    assert client.get("/").status_code == 200
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/alpine.min.js").status_code == 200
    assert client.get("/api/status").json() == {
        "running": False,
        "leads": [],
        "logs": [],
        "config": {
            "search_terms": "",
            "locations": "",
            "max_results": 20,
            "concurrency": 5,
        },
    }


def test_config_validation_and_save(client):
    assert client.post("/config", json={"max_results": "abc"}).status_code == 422
    assert client.post("/config", json={"concurrency": 99}).status_code == 422
    assert (
        client.post(
            "/config",
            content="{oops",
            headers={"Content-Type": "application/json"},
        ).status_code
        == 422
    )
    res = client.post(
        "/config",
        json={
            "search_terms": "Dentists",
            "locations": "Paris",
            "max_results": 30,
            "concurrency": 4,
        },
    )
    assert res.status_code == 200
    assert client.get("/api/status").json()["config"] == {
        "search_terms": "Dentists",
        "locations": "Paris",
        "max_results": 30,
        "concurrency": 4,
    }


def test_csv_append_rewrite_and_download(client):
    assert client.get("/download").status_code == 404
    main.engine._append(ROW)
    main.engine._append(ROW | {"Company": "Beta", "Maps URL": "https://maps.test/2"})
    leads = main.engine.read_leads()
    assert [lead["Company"] for lead in leads] == ["Acme", "Beta"]
    res = client.get("/download")
    assert res.status_code == 200
    assert "Acme" in res.text
    leads[0]["Email"] = "a@acme.test"
    main.engine._rewrite(leads)
    assert main.engine.read_leads()[0]["Email"] == "a@acme.test"


def test_clear_and_unknown_action(client):
    main.engine._append(ROW)
    main.engine._seen_urls.add(ROW["Maps URL"])
    assert client.post("/control/clear").status_code == 200
    assert not main.DB_FILE.exists()
    assert main.engine._seen_urls == set()
    assert client.get("/download").status_code == 404
    assert client.post("/control/nope").status_code == 400


def test_places_retries_transient_status(monkeypatch):
    async def no_sleep(_):
        pass

    monkeypatch.setattr(main.asyncio, "sleep", no_sleep)
    session = FakeSession([FakeResponse(429), FakeResponse(200, {"places": []})])
    assert asyncio.run(main._fetch_page(session, "key", {})) == {"places": []}
    assert session.calls == 2


def test_places_does_not_retry_forbidden(monkeypatch):
    async def no_sleep(_):
        pass

    monkeypatch.setattr(main.asyncio, "sleep", no_sleep)
    session = FakeSession([FakeResponse(403)])
    assert asyncio.run(main._fetch_page(session, "key", {})) is None
    assert session.calls == 1

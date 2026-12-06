from fastapi.testclient import TestClient

from melody.server import app


def _production(monkeypatch, tmp_path):
    monkeypatch.setenv("MELODY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MELODY_REQUIRE_LOGIN", "1")
    monkeypatch.setenv("MELODY_SECRET", "test-secret")
    monkeypatch.setenv("MELODY_ADMIN_USER", "ada")
    monkeypatch.setenv("MELODY_ADMIN_PASSWORD", "password-ada")
    monkeypatch.setenv("MELODY_ADMIN_TEAM", "Acme search")


def test_each_search_team_keeps_its_own_workspace(tmp_path, monkeypatch):
    _production(monkeypatch, tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/workspace").status_code == 401
        assert client.post("/api/login", json={"username": "ada", "password": "nope"}).status_code == 401
        signed = client.post("/api/login", json={"username": "ada", "password": "password-ada"})
        assert signed.status_code == 200
        assert signed.json()["team_name"] == "Acme search"
        assert signed.json()["admin"] is True
        saved = client.post("/api/use-case", json={"Who are you?/What is your company?": "Acme shoes"})
        assert saved.status_code == 200
        created = client.post("/api/teams", json={
            "team": "Beacon search",
            "username": "bea",
            "password": "password-bea",
        })
        assert created.status_code == 200
        assert created.json()["team"] == "beacon-search"

    with TestClient(app) as beacon:
        assert beacon.post("/api/login", json={"username": "bea", "password": "password-bea"}).status_code == 200
        company = beacon.get("/api/workspace").json()["use_case"]["Who are you?/What is your company?"]
        assert company != "Acme shoes"
        assert beacon.post("/api/teams", json={
            "team": "Other",
            "username": "cy",
            "password": "password-cy",
        }).status_code == 403


def test_login_stays_off_without_the_production_flag(tmp_path, monkeypatch):
    monkeypatch.delenv("MELODY_REQUIRE_LOGIN", raising=False)
    monkeypatch.setenv("MELODY_DATA_DIR", str(tmp_path))
    with TestClient(app) as client:
        session = client.get("/api/session")
        assert session.status_code == 200
        assert session.json()["required"] is False
        assert client.get("/api/workspace").status_code == 200

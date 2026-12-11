"""Tests for the protected full health check (/health/full)."""

import os

import pytest

TOKEN = "test-health-token"


@pytest.fixture()
def token_env(monkeypatch):
    monkeypatch.setenv("HEALTHCHECK_TOKEN", TOKEN)
    yield TOKEN


@pytest.fixture()
def planning_unit(app):
    from app.models import db, PlanningUnit, Organization
    org = Organization.query.first()
    pu = PlanningUnit(name="Sales Support", is_active=True,
                      organization_id=org.id if org else None)
    db.session.add(pu)
    db.session.commit()
    return pu


def _get(client, token=TOKEN, **kw):
    headers = {"X-Health-Token": token} if token else {}
    return client.get("/health/full", headers=headers, **kw)


def _checks(body):
    return {(a["area"], c["name"]): c for a in body["areas"] for c in a["checks"]}


class TestProtection:
    def test_off_without_env_var(self, client, monkeypatch):
        monkeypatch.delenv("HEALTHCHECK_TOKEN", raising=False)
        assert _get(client, token="anything").status_code == 404

    def test_missing_token_is_404(self, client, token_env):
        assert client.get("/health/full").status_code == 404

    def test_wrong_token_is_404(self, client, token_env):
        assert _get(client, token="wrong").status_code == 404

    def test_token_in_query_string_is_ignored(self, client, token_env):
        assert client.get(f"/health/full?token={TOKEN}").status_code == 404

    def test_bearer_header_works(self, client, token_env, admin_user):
        resp = client.get("/health/full?areas=database",
                          headers={"Authorization": f"Bearer {TOKEN}"})
        assert resp.status_code in (200, 503)
        assert resp.get_json()["areas"]


class TestFullRun:
    def test_runs_every_area(self, client, token_env, admin_user, planning_unit):
        resp = _get(client)
        assert resp.status_code in (200, 503)
        body = resp.get_json()
        assert body["status"] in ("pass", "warn", "fail")
        areas = {a["area"] for a in body["areas"]}
        for expected in ("deploy", "database", "connections", "login", "dashboard",
                         "people", "scheduling", "forecasting", "capacity", "realtime",
                         "data_import", "attendance", "notifications", "shift_notes",
                         "reports", "settings"):
            assert expected in areas, f"missing area {expected}"
        checks = _checks(body)
        # Signed-in pages really ran as the admin (not bounced to login)
        assert checks[("scheduling", "scheduling page")]["status"] == "pass"
        assert checks[("scheduling", "load schedule")]["status"] == "pass"
        assert checks[("login", "pages need a login")]["status"] == "pass"
        assert checks[("database", "connection")]["status"] == "pass"
        assert checks[("database", "tables match models")]["status"] == "pass"
        assert resp.headers["Cache-Control"] == "no-store"

    def test_output_holds_no_user_details(self, client, token_env, admin_user, planning_unit):
        user, _pw = admin_user
        text = _get(client).get_data(as_text=True)
        assert user.email not in text
        assert user.display_name not in text

    def test_areas_filter(self, client, token_env, admin_user):
        body = _get(client, query_string={"areas": "database"}).get_json()
        assert {a["area"] for a in body["areas"]} == {"database"}

    def test_missing_sheet_key_is_reported_not_crashing(self, client, token_env, admin_user, monkeypatch):
        monkeypatch.delenv("CAPACITY_SHEET_KEY", raising=False)
        body = _get(client, query_string={"areas": "connections"}).get_json()
        sheets = _checks(body)[("connections", "Google Sheets")]
        assert sheets["status"] == "warn"
        assert "No Google Sheet key configured" in sheets["detail"]

    def test_broken_page_is_caught(self, app, client, token_env, admin_user, planning_unit):
        def boom():
            raise NameError("name 'db' is not defined")
        app.view_functions["shift_notes.index"] = boom
        body = _get(client, query_string={"areas": "shift_notes", "demo": "0"}).get_json()
        page = _checks(body)[("shift_notes", "shift notes page")]
        assert page["status"] == "fail"
        assert "NameError" in page["detail"]
        assert body["status"] == "fail"

    def test_no_admin_account(self, client, token_env):
        body = _get(client, query_string={"areas": "login"}).get_json()
        user_check = _checks(body)[("login", "check user")]
        assert user_check["status"] == "fail"


class TestReadOnly:
    def test_write_sql_detection(self):
        from app.routes.health_full import _is_write_sql
        for sql in ("INSERT INTO x VALUES (1)", "  update x set a=1", "DELETE FROM x",
                    "/* c */ DROP TABLE x", "-- note\nALTER TABLE x ADD y int",
                    "WITH a AS (SELECT 1) INSERT INTO x SELECT * FROM a",
                    "TRUNCATE x", "PRAGMA query_only = 0"):
            assert _is_write_sql(sql), sql
        for sql in ("SELECT 1", "select * from users limit 0", "WITH a AS (SELECT 1) SELECT * FROM a",
                    "PRAGMA table_info(users)", "SHOW search_path"):
            assert not _is_write_sql(sql), sql

    def test_writes_blocked_during_check_and_allowed_after(self, app, client, token_env, admin_user):
        from app.models import db, Notification
        from app.routes import health_full as hf
        user, _pw = admin_user
        _get(client, query_string={"areas": "database"})  # installs the guard

        token = hf._read_only.set(True)
        try:
            db.session.add(Notification(user_id=user.id, title="should not save"))
            with pytest.raises(Exception):
                db.session.commit()
            db.session.rollback()
        finally:
            hf._read_only.reset(token)

        assert Notification.query.filter_by(title="should not save").count() == 0
        db.session.add(Notification(user_id=user.id, title="normal write"))
        db.session.commit()
        assert Notification.query.filter_by(title="normal write").count() == 1

    def test_full_run_saves_nothing(self, client, token_env, admin_user, planning_unit):
        from app.models import db
        tables = [t.name for t in db.metadata.sorted_tables]

        def counts():
            return {t: db.session.execute(db.text(f"SELECT COUNT(*) FROM {t}")).scalar()
                    for t in tables}

        before = counts()
        _get(client)
        db.session.rollback()
        assert counts() == before


class TestCodeScan:
    def test_finds_missing_import(self, tmp_path):
        from app.routes.health_full import _find_undefined
        pkg = tmp_path / "app"
        pkg.mkdir()
        (pkg / "good.py").write_text(
            "import os\n"
            "from x import y\n"
            "CONST = 1\n"
            "def f():\n"
            "    from z import w\n"
            "    return os.path, y, CONST, w, len([])\n"
            "def g():\n"
            "    global LATER\n"
            "    LATER = 2\n"
            "def h():\n"
            "    return LATER\n"
        )
        (pkg / "bad.py").write_text(
            "def other():\n"
            "    from app.models import db\n"
            "    return db\n"
            "def staffing():\n"
            "    return db.session\n"
        )
        hits = _find_undefined(str(pkg))
        assert len(hits) == 1
        assert "bad.py" in hits[0] and "staffing" in hits[0] and "'db'" in hits[0]

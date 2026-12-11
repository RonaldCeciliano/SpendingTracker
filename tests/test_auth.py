"""Authentication and authorization regressions using isolated databases/clients."""
from datetime import date
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest
from werkzeug.security import check_password_hash

from database.db import (create_expense, create_user, delete_expense, get_db,
                         get_expense, get_expenses, get_spending_summary, update_expense)
from conftest import TEST_PASSWORD_HASH, verified_user
from test_add_expense import FormParser
from test_export_expenses import pdf_text
from test_export_records import package, report_text


def token(client, path="/login"):
    response = client.get(path)
    assert response.status_code == 200
    return FormParser(response.text).values["csrf_token"]


def registration(client, **overrides):
    data = dict(name=" New User ", email=" NEW@Example.COM ", password="secure-password",
                csrf_token=token(client, "/register"))
    data.update(overrides)
    return client.post("/register", data=data)


def outbox_codes(app):
    return {
        path: re.search(r"\b[0-9]{6}\b", message.get_content())[0]
        for path in Path(app.config["VERIFICATION_OUTBOX"]).glob("*.eml")
        for message in [BytesParser(policy=policy.default).parsebytes(path.read_bytes())]
    }


def submit_code(client, code):
    return client.post("/verify-email", data=dict(code=code, csrf_token=token(client, "/verify-email")))


def test_registration_hash_normalization_session_and_navigation(anonymous_client, app):
    old_token = token(anonymous_client)
    with anonymous_client.session_transaction() as session:
        session["stale"] = "clear me"
    response = registration(anonymous_client)
    assert response.status_code == 303 and response.location == "/verify-email"
    assert anonymous_client.get("/dashboard").status_code == 302
    with app.app_context():
        user = get_db().execute("SELECT * FROM users WHERE email = 'new@example.com'").fetchone()
        assert user["full_name"] == "New User" and user["created_at"]
        assert check_password_hash(user["password_hash"], "secure-password")
        assert user["password_hash"] != "secure-password"
        user_id = user["id"]
        sent_code, = outbox_codes(app).values()
        saved = get_db().execute("SELECT * FROM email_verifications WHERE user_id = ?", (user_id,)).fetchone()
        assert saved["code_digest"] != sent_code
        assert saved["expires_at"] - saved["sent_at"] == 300
    with anonymous_client.session_transaction() as session:
        assert "user_id" not in session and session["pending_user_id"] == user_id
        assert sent_code not in str(dict(session))
    response = submit_code(anonymous_client, sent_code)
    assert response.status_code == 303 and response.location == "/"
    with anonymous_client.session_transaction() as session:
        assert session["user_id"] == user_id and session.permanent
        assert session["expense_csrf_token"] != old_token
        assert "stale" not in session
        assert "password" not in str(dict(session))
    page = anonymous_client.get("/")
    assert "Log out" in page.text and "New User" in page.text
    assert '>Sign in</a>' not in page.text
    assert page.headers["Cache-Control"] == "private, no-store"
    assert "HttpOnly" in response.headers["Set-Cookie"]
    assert "SameSite=Lax" in response.headers["Set-Cookie"]


def test_email_code_expires_after_five_minutes_and_resend_replaces_it(anonymous_client, app, monkeypatch):
    now = 1000
    monkeypatch.setattr("app.time", lambda: now)
    codes = iter([123456, 234567])
    monkeypatch.setattr("app.secrets.randbelow", lambda _: next(codes, 345678))
    assert registration(anonymous_client).status_code == 303
    assert len(outbox_codes(app)) == 1
    now += 300
    assert "expired" in submit_code(anonymous_client, "123456").text
    response = anonymous_client.post("/verify-email", data={
        "action": "resend", "csrf_token": token(anonymous_client, "/verify-email"),
    })
    assert response.status_code == 303 and len(outbox_codes(app)) == 2
    assert "incorrect" in submit_code(anonymous_client, "123456").text
    now += 299
    assert submit_code(anonymous_client, "234567").location == "/"
    assert anonymous_client.post("/verify-email", data={"code": "234567"}).location == "/login"


def test_unverified_existing_account_requires_code_and_limits_attempts(anonymous_client, app, monkeypatch):
    monkeypatch.setattr("app.secrets.randbelow", lambda _: 123456)
    with app.app_context():
        create_user(full_name="Existing User", email="existing@example.com", password_hash=TEST_PASSWORD_HASH)
    response = anonymous_client.post("/login", data={
        "email": "existing@example.com", "password": "test-password",
        "csrf_token": token(anonymous_client), "next": "/expenses",
    })
    assert response.location == "/verify-email"
    assert anonymous_client.get("/verify-email").headers["Cache-Control"] == "private, no-store"
    assert "expired" in anonymous_client.post("/verify-email", data={"code": "123456"}).text
    response = anonymous_client.post("/verify-email", data={
        "action": "resend", "csrf_token": token(anonymous_client, "/verify-email"),
    })
    assert "Wait a minute" in response.text and len(outbox_codes(app)) == 1
    for _ in range(4):
        assert "incorrect" in submit_code(anonymous_client, "111111").text
    assert "Too many attempts" in submit_code(anonymous_client, "111111").text
    assert "Too many attempts" in submit_code(anonymous_client, "123456").text
    assert anonymous_client.get("/expenses").status_code == 302


@pytest.mark.parametrize("fields,message", [
    ({"name": " "}, "full name"), ({"name": "x" * 201}, "full name"),
    ({"email": ""}, "valid email"), ({"email": "no-at-sign"}, "valid email"),
    ({"email": "a@b"}, "valid email"), ({"email": "a@b..com"}, "valid email"),
    ({"email": "a b@example.com"}, "valid email"),
    ({"email": "a@b!.com"}, "valid email"),
    ({"email": "a..b@example.com"}, "valid email"),
    ({"password": "short"}, "between 8 and 1024"),
    ({"password": "x" * 1025}, "between 8 and 1024"),
])
def test_registration_validation(anonymous_client, app, fields, message):
    response = registration(anonymous_client, **fields)
    assert response.status_code == 400 and message in response.text
    values = FormParser(response.text).values
    assert values["name"] == fields.get("name", "New User").strip()
    assert values["email"] == fields.get("email", "NEW@Example.COM").strip()
    assert values["password"] == ""
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_duplicate_registration(anonymous_client, app):
    response = registration(anonymous_client, email=" TEST@EXAMPLE.COM ")
    assert response.status_code == 400 and "already exists" in response.text
    with anonymous_client.session_transaction() as session:
        assert "user_id" not in session
    with app.app_context():
        with pytest.raises(sqlite3.IntegrityError):
            create_user(full_name="Duplicate", email="TEST@example.com", password_hash=TEST_PASSWORD_HASH)


def test_login_success(anonymous_client):
    csrf = token(anonymous_client)
    response = anonymous_client.post("/login", data=dict(email=" TEST@Example.COM ",
        password="test-password", csrf_token=csrf, next="/expenses?search=polish"))
    assert response.status_code == 303 and response.location == "/expenses?search=polish"
    with anonymous_client.session_transaction() as session:
        assert session["user_id"] == 1 and session["expense_csrf_token"] != csrf


@pytest.mark.parametrize("email,password", [("test@example.com", "wrong"),
    ("missing@example.com", "test-password"), ("", ""), ("bad", "x"),
    ("test@example.com", "x" * 1025)])
def test_login_failure_generic(anonymous_client, email, password):
    response = anonymous_client.post("/login", data=dict(email=email, password=password,
        csrf_token=token(anonymous_client)))
    assert response.status_code == 400 and "Invalid email or password." in response.text
    assert FormParser(response.text).values["password"] == ""
    with anonymous_client.session_transaction() as session:
        assert "user_id" not in session


@pytest.mark.parametrize("path", ["/login", "/register", "/logout"])
@pytest.mark.parametrize("bad_token", [None, "wrong", "☃"])
def test_auth_csrf(client, path, bad_token):
    data = dict(name="User", email="test@example.com", password="test-password")
    if bad_token is not None:
        data["csrf_token"] = bad_token
    response = client.post(path, data=data)
    assert response.status_code == 400 and "form session expired" in response.text
    with client.session_transaction() as session:
        assert session["user_id"] == 1


def test_logout(client):
    assert client.get("/logout").status_code == 405
    csrf = token(client, "/expenses")
    response = client.post("/logout", data={"csrf_token": csrf})
    assert response.status_code == 303 and response.location == "/"
    with client.session_transaction() as session:
        assert not session
    assert client.get("/expenses").status_code == 302
    assert '>Sign in</a>' in client.get("/").text


@pytest.mark.parametrize("path,method", [("/dashboard", "get"), ("/profile", "get"),
    ("/expenses", "get"), ("/expenses?search=secret", "get"),
    ("/expenses/add", "get"), ("/expenses/add", "post"),
    ("/expenses/1/edit", "get"), ("/expenses/1/edit", "post"),
    ("/expenses/1/delete", "post"), ("/expenses/1/receipt", "get"),
    ("/expenses/export", "get"), ("/expenses/export-records", "get")])
def test_protected_routes(anonymous_client, path, method):
    response = getattr(anonymous_client, method)(path)
    assert response.status_code == 302
    assert urlsplit(response.location).path == "/login"
    if method == "get":
        assert parse_qs(urlsplit(response.location).query)["next"] == [path]


@pytest.mark.parametrize("path", ["/", "/login", "/register", "/terms", "/privacy", "/static/css/style.css"])
def test_public_routes(anonymous_client, path):
    assert anonymous_client.get(path).status_code == 200


@pytest.mark.parametrize("destination", ["https://evil.test", "//evil.test", "/\\evil.test",
    "javascript:alert(1)", "/\nevil.test", "///evil.test"])
@pytest.mark.parametrize("route", ["/login", "/register"])
def test_no_open_redirect(anonymous_client, route, destination):
    data = dict(name="User", email="test@example.com" if route == "/login" else "new@example.com",
                password="test-password", next=destination, csrf_token=token(anonymous_client, route))
    response = anonymous_client.post(route, data=data)
    if route == "/register":
        assert response.location == "/verify-email"
        code, = outbox_codes(anonymous_client.application).values()
        response = submit_code(anonymous_client, code)
    assert response.status_code == 303 and response.location == "/"


@pytest.fixture
def owners(app, client):
    other = app.test_client()
    with app.app_context():
        other_id = verified_user(full_name="Other", email="other@example.com", password_hash=TEST_PASSWORD_HASH)
        ids = []
        paths = []
        for user_id, vendor, amount in [(1, "OwnerSecret", 1234), (other_id, "OtherSecret", 99999)]:
            path = Path(app.config["RECEIPT_UPLOAD_DIR"]) / (f"{user_id:032x}.png")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"\x89PNG\r\n\x1a\n" + vendor.encode())
            ids.append(create_expense(user_id=user_id, date=date.today().isoformat(),
                vendor=vendor, amount=amount, category="Other", description=vendor,
                notes=vendor, receipt_path=path.name))
            paths.append(path)
    with other.session_transaction() as session:
        session["user_id"] = other_id
    return [(client, 1, ids[0], paths[0], "OwnerSecret", 1234),
            (other, other_id, ids[1], paths[1], "OtherSecret", 99999)]


def test_bidirectional_isolation(app, owners):
    for owner, stranger in [owners, owners[::-1]]:
        client, user_id, expense_id, path, vendor, amount = owner
        _, _, foreign_id, foreign_path, foreign_vendor, _ = stranger
        for url in ["/", "/dashboard", "/expenses", "/expenses?search=Secret",
                    "/expenses?category=Other", "/expenses?start_date=2000-01-01&end_date=2099-12-31"]:
            response = client.get(url)
            assert response.status_code == 200
            assert vendor in response.text and foreign_vendor not in response.text
        for url in ["/expenses", "/expenses/export", "/expenses/export-records"]:
            response = client.get(url, query_string={"search": foreign_vendor})
            if url != "/expenses":
                assert response.status_code == 303
            else:
                assert 'class="expense-history-card"' not in response.text
        filters = {"search": "Secret", "category": "Other",
                   "start_date": "2000-01-01", "end_date": "2099-12-31"}
        filtered_pdf = pdf_text(client.get("/expenses/export", query_string=filters))
        assert vendor in filtered_pdf and foreign_vendor not in filtered_pdf
        _, filtered_archive = package(client, filters)
        assert vendor in report_text(filtered_archive)
        assert foreign_vendor not in report_text(filtered_archive)
        assert [filtered_archive.read(name) for name in filtered_archive.namelist()
                if "/Receipts/" in name] == [path.read_bytes()]
        text = pdf_text(client.get("/expenses/export"))
        assert vendor in text and foreign_vendor not in text
        _, archive = package(client)
        text = report_text(archive)
        assert vendor in text and foreign_vendor not in text
        receipts = [archive.read(name) for name in archive.namelist() if "/Receipts/" in name]
        assert receipts == [path.read_bytes()]
        assert foreign_path.read_bytes() not in receipts
        assert client.get(f"/expenses/{expense_id}/receipt").data == path.read_bytes()
        assert client.get(f"/expenses/{foreign_id}/receipt").status_code == 404
        with app.app_context():
            summary = get_spending_summary(date.today(), ["Other"], user_id=user_id)
            assert summary["month_total"] == summary["year_total"] == amount
            assert summary["category_totals"] == {"Other": amount}
            assert summary["expense_count"] == 1
            assert [row["id"] for row in summary["recent_expenses"]] == [expense_id]
            assert get_expense(foreign_id, user_id=user_id) is None
            assert not delete_expense(foreign_id, user_id=user_id)
            assert not update_expense(foreign_id, user_id=user_id, date=date.today().isoformat(),
                                     vendor="Attack", amount=1, category="Other")


@pytest.mark.parametrize("action", ["edit", "delete", "remove", "replace"])
def test_cross_user_mutations_leave_records_and_files_unchanged(app, owners, action):
    for owner, stranger in [owners, owners[::-1]]:
        client = owner[0]
        foreign_id, foreign_path = stranger[2:4]
        with app.app_context():
            before = [dict(row) for row in get_db().execute("SELECT * FROM expenses")]
        data = dict(csrf_token=token(client, "/expenses"), date="2026-01-01",
                    vendor="Attack", amount="1.00", category="Other")
        if action == "remove":
            data["remove_receipt"] = "1"
        if action == "replace":
            data["receipt"] = (BytesIO(b"\x89PNG\r\n\x1a\nattack"), "new.png")
        route = f"/expenses/{foreign_id}/" + ("delete" if action == "delete" else "edit")
        if action == "edit":
            assert client.get(route).status_code == 404
        assert client.post(route, data=data).status_code == 404
        assert foreign_path.exists()
        with app.app_context():
            assert [dict(row) for row in get_db().execute("SELECT * FROM expenses")] == before
        assert sorted(foreign_path.parent.iterdir()) == sorted([owners[0][3], owners[1][3]])


def test_submitted_owner_is_ignored(app, owners):
    client = owners[1][0]
    response = client.post("/expenses/add", data=dict(csrf_token=token(client, "/expenses/add"),
        user_id=1, date="2026-01-01", vendor="New", amount="1.00", category="Other"))
    assert response.status_code == 303
    with app.app_context():
        assert get_db().execute("SELECT user_id FROM expenses WHERE vendor = 'New'").fetchone()[0] == owners[1][1]


@pytest.mark.parametrize("user_id", [999, "1", -1, 2**100])
def test_invalid_session_user_is_rejected(anonymous_client, user_id):
    with anonymous_client.session_transaction() as session:
        session["user_id"] = user_id
    assert anonymous_client.get("/expenses").status_code == 302


@pytest.mark.parametrize("secret", [None, "short"])
def test_secret_configuration_required(app, anonymous_client, monkeypatch, secret):
    monkeypatch.setitem(app.config, "SECRET_KEY", secret)
    with pytest.raises(RuntimeError, match="Set SECRET_KEY"):
        anonymous_client.get("/")


def test_legacy_initialization_refuses_without_changes(app, tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE expenses (id INTEGER PRIMARY KEY, vendor TEXT)")
        db.execute("INSERT INTO expenses VALUES (1, 'Keep me')")
    before = path.read_bytes()
    app.config["DATABASE"] = str(path)
    result = app.test_cli_runner().invoke(args=["init-db"])
    assert result.exit_code != 0 and "No data was changed" in result.output
    assert path.read_bytes() == before


def test_owner_constraints(app):
    with app.app_context():
        for user_id in (None, 999):
            with pytest.raises(sqlite3.IntegrityError):
                create_expense(user_id=user_id, date="2026-01-01", vendor="V", amount=1, category="Other")
        for operation in (get_expenses,):
            with pytest.raises(TypeError):
                operation()


def test_csrf_is_bound_to_session_and_rotates(anonymous_client, app):
    other = app.test_client()
    foreign_token = token(other)
    assert anonymous_client.post("/login", data=dict(email="test@example.com",
        password="test-password", csrf_token=foreign_token)).status_code == 400
    csrf = token(anonymous_client)
    assert anonymous_client.post("/login", data=dict(email="test@example.com",
        password="test-password", csrf_token=csrf)).status_code == 303
    assert anonymous_client.post("/logout", data={"csrf_token": csrf}).status_code == 400


def test_tampered_cookie_cannot_authenticate(anonymous_client):
    anonymous_client.set_cookie("session", "eyJ1c2VyX2lkIjoxfQ.invalid.signature")
    assert anonymous_client.get("/expenses").status_code == 302


def test_registration_storage_failure_does_not_expose_secrets(anonymous_client, monkeypatch):
    def unavailable(**kwargs):
        raise sqlite3.OperationalError("private database details")
    monkeypatch.setattr("app.create_user", unavailable)
    response = registration(anonymous_client)
    assert response.status_code == 503
    assert "could not be saved" in response.text
    assert "private database details" not in response.text
    assert "secure-password" not in response.text

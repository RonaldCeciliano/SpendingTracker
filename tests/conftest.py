import pytest
from app import app as flask_app
from database.db import create_user, get_db, init_db
from werkzeug.security import generate_password_hash

TEST_PASSWORD_HASH = generate_password_hash("test-password")


def verified_user(**fields):
    user_id = create_user(**fields)
    db = get_db()
    with db:
        db.execute(
            "INSERT INTO email_verifications (user_id, sent_at, expires_at, verified_at) VALUES (?, 0, 0, 0)",
            (user_id,),
        )
    return user_id


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setitem(flask_app.config, "TESTING", True)
    monkeypatch.setitem(flask_app.config, "DATABASE", str(tmp_path / "expenses.db"))
    monkeypatch.setitem(flask_app.config, "SECRET_KEY", "test-secret-that-is-at-least-32-characters")
    monkeypatch.setitem(flask_app.config, "RECEIPT_UPLOAD_DIR", str(tmp_path / "receipts"))
    monkeypatch.setitem(flask_app.config, "VERIFICATION_OUTBOX", str(tmp_path / "mail"))
    with flask_app.app_context():
        init_db()
        verified_user(full_name="Test User", email="test@example.com", password_hash=TEST_PASSWORD_HASH)
    return flask_app


@pytest.fixture
def db(app):
    with app.app_context():
        yield get_db()


@pytest.fixture
def client(app):
    """Existing expense tests exercise the application as a signed-in owner."""
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = 1
    return client


@pytest.fixture
def anonymous_client(app):
    return app.test_client()

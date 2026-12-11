"""SQLite expense storage. Amounts are integer cents, never floating-point money.

For example, an expense of 12.34 is stored as amount=1234. Dates use
YYYY-MM-DD. All expenses use the same currency with two decimal places;
currency conversion and receipt file handling are outside this module.
"""

import hmac
import sqlite3
from pathlib import Path

import click
from flask import current_app, g


def get_db():
    """Reuse one connection for the current Flask application context."""
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.create_function("casefold", 1, lambda value: (value or "").casefold(), deterministic=True)
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def create_expense(*, user_id, date, vendor, amount, category, payment_method=None,
                   description=None, notes=None, receipt_path=None):
    """Save validated expense data, with amount already expressed in cents."""
    db = get_db()
    with db:
        cursor = db.execute(
            """INSERT INTO expenses
               (user_id, date, vendor, amount, category, payment_method, description, notes, receipt_path)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, date, vendor, amount, category, payment_method, description, notes, receipt_path),
        )
    return cursor.lastrowid


def get_expenses(*, user_id, search="", category="", start_date="", end_date=""):
    """Filter history with validated ISO date bounds; preserve date/ID ordering."""
    conditions = ["user_id = ?"]
    parameters = [user_id]
    if search:
        conditions.append("(instr(casefold(vendor), ?) > 0 OR instr(casefold(description), ?) > 0)")
        parameters.extend([search.casefold(), search.casefold()])
    if category:
        conditions.append("category = ?")
        parameters.append(category)
    if start_date:
        conditions.append("date >= ?")
        parameters.append(start_date)
    if end_date:
        conditions.append("date <= ?")
        parameters.append(end_date)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    return get_db().execute(
        """SELECT id, date, vendor, amount, category, payment_method, description, notes, receipt_path
           FROM expenses""" + where + " ORDER BY date DESC, id DESC", parameters,
    ).fetchall()


def get_spending_summary(reference_date, categories, *, user_id):
    """Summarize stored cents using one reference date and exact Python integers.

    Category totals/count cover all time. Month/year totals include the entire
    calendar period, including any future-dated entries in that period. Stream
    only summary fields so totals cannot overflow SQLite's 64-bit SUM.
    """
    year = f"{reference_date.year:04d}"
    month_totals = [0] * 12
    category_totals = dict.fromkeys(categories, 0)
    expense_count = 0
    for expense in get_db().execute("SELECT date, amount, category FROM expenses WHERE user_id = ?", (user_id,)):
        expense_count += 1
        category = expense["category"]
        category_totals[category] = category_totals.get(category, 0) + expense["amount"]
        if expense["date"][:4] == year:
            month_totals[int(expense["date"][5:7]) - 1] += expense["amount"]
    recent_expenses = get_db().execute(
        """SELECT id, date, vendor, amount, category FROM expenses
           WHERE user_id = ? ORDER BY date DESC, id DESC LIMIT ?""", (user_id, 5),
    ).fetchall()
    return {
        "month_total": month_totals[reference_date.month - 1],
        "year_total": sum(month_totals),
        "expense_count": expense_count,
        "category_totals": category_totals,
        "month_totals": month_totals,
        "recent_expenses": recent_expenses,
    }


def get_expense(expense_id, *, user_id):
    """Return one expense, or None when its ID does not exist."""
    if not 0 < expense_id <= 9223372036854775807:
        return None
    return get_db().execute(
        "SELECT * FROM expenses WHERE id = ? AND user_id = ?", (expense_id, user_id)
    ).fetchone()


def update_expense(expense_id, *, user_id, date, vendor, amount, category,
                   payment_method=None, description=None, notes=None, receipt_path=None):
    """Update validated fields in place; return whether a record was found."""
    db = get_db()
    with db:
        cursor = db.execute(
            """UPDATE expenses SET date = ?, vendor = ?, amount = ?, category = ?,
               payment_method = ?, description = ?, notes = ?, receipt_path = ? WHERE id = ? AND user_id = ?""",
            (date, vendor, amount, category, payment_method, description, notes, receipt_path, expense_id, user_id),
        )
    return cursor.rowcount == 1


def delete_expense(expense_id, *, user_id):
    """Delete only the selected expense; return whether it existed."""
    db = get_db()
    with db:
        cursor = db.execute("DELETE FROM expenses WHERE id = ? AND user_id = ?", (expense_id, user_id))
    return cursor.rowcount == 1


def close_db(exception=None):
    """Close the context's connection, including after request failures."""
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    """Create the expense table without deleting existing expense records."""
    db = get_db()
    columns = {row["name"] for row in db.execute("PRAGMA table_info(expenses)")}
    if columns and "user_id" not in columns:
        raise click.ClickException(
            "Legacy expense database detected. No data was changed. Stop the server, "
            "back up/rename expense_tracker.db, then run flask --app app init-db. "
            "See README.md for exact development reset steps."
        )
    db.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            full_name TEXT NOT NULL CHECK (length(trim(full_name)) BETWEEN 1 AND 200),
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            date TEXT NOT NULL CHECK (
                length(date) = 10
                AND date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                AND date(date, '+0 days') IS date
            ),
            vendor TEXT NOT NULL CHECK (length(trim(vendor)) > 0),
            amount INTEGER NOT NULL CHECK (
                typeof(amount) = 'integer' AND amount >= 0
            ),
            category TEXT NOT NULL CHECK (length(trim(category)) > 0),
            payment_method TEXT,
            description TEXT,
            notes TEXT,
            receipt_path TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS expenses_user_date ON expenses(user_id, date DESC, id DESC)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS email_verifications (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            code_digest TEXT,
            sent_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            verified_at INTEGER
        )
    """)
    db.commit()


@click.command("init-db")
def init_db_command():
    """Initialize database tables, preserving any existing data."""
    init_db()
    click.echo("Expense database initialized.")


def init_app(app):
    """Register database configuration, cleanup, and the initialization command."""
    app.config.setdefault("DATABASE", str(Path(app.root_path) / "expense_tracker.db"))
    app.teardown_appcontext(close_db)
    app.cli.add_command(init_db_command)


def create_user(*, full_name, email, password_hash):
    """Store an already hashed password; uniqueness is enforced by SQLite."""
    db = get_db()
    with db:
        cursor = db.execute(
            "INSERT INTO users (full_name, email, password_hash) VALUES (?, ?, ?)",
            (full_name, email.strip().casefold(), password_hash),
        )
    return cursor.lastrowid


def get_user(user_id):
    """Session lookup deliberately excludes the password hash."""
    return get_db().execute(
        """SELECT users.id, full_name, email, created_at, verified_at
           FROM users LEFT JOIN email_verifications ON users.id = email_verifications.user_id
           WHERE users.id = ?""", (user_id,)
    ).fetchone()


def get_user_by_email(email):
    return get_db().execute(
        """SELECT users.*, verified_at
           FROM users LEFT JOIN email_verifications ON users.id = email_verifications.user_id
           WHERE email = ?""", (email.strip().casefold(),)
    ).fetchone()


def issue_email_code(user_id, digest, now, *, lifetime, resend_wait):
    db = get_db()
    with db:
        cursor = db.execute(
            """INSERT INTO email_verifications (user_id, code_digest, sent_at, expires_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET code_digest = excluded.code_digest,
                   sent_at = excluded.sent_at, expires_at = excluded.expires_at, attempts = 0
               WHERE verified_at IS NULL AND sent_at <= ?""",
            (user_id, digest, now, now + lifetime, now - resend_wait),
        )
    return cursor.rowcount == 1


def invalidate_email_code(user_id, digest):
    db = get_db()
    with db:
        db.execute(
            "UPDATE email_verifications SET code_digest = NULL WHERE user_id = ? AND code_digest = ?",
            (user_id, digest),
        )


def verify_email_code(user_id, digest, now, *, max_attempts):
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT code_digest, expires_at, attempts FROM email_verifications
               WHERE user_id = ? AND verified_at IS NULL""", (user_id,),
        ).fetchone()
        if not row or not row["code_digest"] or row["expires_at"] <= now:
            return "expired"
        if row["attempts"] >= max_attempts:
            return "locked"
        if not hmac.compare_digest(row["code_digest"], digest):
            attempts = row["attempts"] + 1
            db.execute("UPDATE email_verifications SET attempts = ? WHERE user_id = ?",
                       (attempts, user_id))
            return "locked" if attempts == max_attempts else "incorrect"
        db.execute(
            "UPDATE email_verifications SET verified_at = ?, code_digest = NULL WHERE user_id = ?",
            (now, user_id),
        )
    return "verified"

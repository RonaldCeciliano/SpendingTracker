import calendar
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from time import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, abort, flash, g, redirect, render_template, request, send_file, session, url_for

from werkzeug.security import check_password_hash, generate_password_hash

from database.db import (
    create_user, get_user, get_user_by_email,
    create_expense, delete_expense as delete_expense_record, get_expense,
    get_expenses, get_spending_summary, init_app, invalidate_email_code, issue_email_code,
    update_expense, verify_email_code,
)
from verification_email import send_verification_email

from expense_report import build_expense_report
from expense_records import build_records_package

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    RECEIPT_UPLOAD_DIR=os.path.join(app.instance_path, "receipts"),
    MAX_RECEIPT_SIZE=5 * 1024 * 1024,
    MAX_CONTENT_LENGTH=6 * 1024 * 1024,
    SMTP_HOST=os.environ.get("SMTP_HOST"),
    SMTP_PORT=os.environ.get("SMTP_PORT", "587"),
    SMTP_USERNAME=os.environ.get("SMTP_USERNAME"),
    SMTP_PASSWORD=os.environ.get("SMTP_PASSWORD"),
    VERIFICATION_EMAIL_FROM=os.environ.get("VERIFICATION_EMAIL_FROM", "no-reply@example.test"),
    VERIFICATION_OUTBOX=os.environ.get("VERIFICATION_OUTBOX"),
)
init_app(app)

# Do comparable password-hashing work even when the account does not exist.
DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_hex(32))
PUBLIC_ENDPOINTS = {"landing", "login", "register", "verify_email", "terms", "privacy", "static"}
EMAIL_CODE_LIFETIME = 5 * 60
EMAIL_CODE_RESEND_WAIT = 60
EMAIL_CODE_MAX_ATTEMPTS = 5
PENDING_SIGN_IN_LIFETIME = 15 * 60


@app.before_request
def load_authenticated_user():
    if not app.config.get("SECRET_KEY") or len(app.config["SECRET_KEY"]) < 32:
        raise RuntimeError("Set SECRET_KEY to a random value of at least 32 characters. See README.md.")
    g.user = None
    user_id = session.get("user_id")
    if type(user_id) is int and 0 < user_id <= 9223372036854775807:
        g.user = get_user(user_id)
    if user_id is not None and (g.user is None or g.user["verified_at"] is None):
        g.user = None
        session.clear()
    if request.endpoint is not None and request.endpoint not in PUBLIC_ENDPOINTS and g.user is None:
        destination = request.full_path.rstrip("?") if request.method == "GET" else url_for("landing")
        return redirect(url_for("login", next=destination))
    session.setdefault("expense_csrf_token", secrets.token_hex(32))


@app.after_request
def prevent_private_caching(response):
    if g.get("user") is not None or request.endpoint in {"login", "register", "verify_email", "logout"}:
        response.headers["Cache-Control"] = "private, no-store"
    return response


def safe_destination(value):
    """Only local absolute paths; reject browser URL normalization edge cases."""
    if not value or not value.startswith("/") or value.startswith("//"):
        return url_for("landing")
    if "\\" in value or any(ord(char) < 33 for char in value):
        return url_for("landing")
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return url_for("landing")
    return value


def valid_email(email):
    """Accept ordinary email addresses with a complete DNS domain."""
    if len(email) > 254 or email.count("@") != 1:
        return False
    local, domain = email.split("@")
    if not re.fullmatch(r"[a-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}", local):
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    labels = domain.split(".")
    return len(labels) >= 2 and all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in labels
    )


def authenticate(user_id):
    session.clear()
    session["user_id"] = user_id
    session.permanent = True
    session["expense_csrf_token"] = secrets.token_hex(32)


def email_code_digest(user_id, code):
    return hmac.new(app.config["SECRET_KEY"].encode(), f"email-verification:{user_id}:{code}".encode(),
                    hashlib.sha256).hexdigest()


def request_email_code(user):
    code = f"{secrets.randbelow(1_000_000):06d}"
    digest = email_code_digest(user["id"], code)
    if not issue_email_code(user["id"], digest, int(time()), lifetime=EMAIL_CODE_LIFETIME,
                            resend_wait=EMAIL_CODE_RESEND_WAIT):
        return "Wait a minute before requesting another code."
    try:
        send_verification_email(user["email"], code)
    except (OSError, ValueError) as error:
        invalidate_email_code(user["id"], digest)
        app.logger.warning("Could not deliver an email confirmation code (%s).", type(error).__name__)
        return "We couldn't send the code. Wait a minute and try again."
    return None


def start_email_verification(user, destination):
    session.clear()
    session.update(pending_user_id=user["id"], pending_until=int(time()) + PENDING_SIGN_IN_LIFETIME,
                   pending_next=destination, expense_csrf_token=secrets.token_hex(32))
    error = request_email_code(user)
    if error:
        flash(error, "error")
    return redirect(url_for("verify_email"), code=303)


EXPENSE_CATEGORIES = (
    "Nail Supplies",
    "Tools & Equipment",
    "Sanitation & PPE",
    "Salon Expenses",
    "Business Fees",
    "Office & Shipping Supplies",
    "Other",
)
EXPENSE_TEXT_LIMITS = {
    "vendor": 200,
    "payment_method": 100,
    "description": 1000,
    "notes": 5000,
}
EXPENSE_FIELDS = ("date", "vendor", "amount", "category", "payment_method", "description", "notes")


def parse_expense_date(value):
    """Validate the ISO calendar date submitted by a native date input."""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError
    return date.fromisoformat(value).isoformat()


def validate_expense(values):
    """Return field errors and normalized data; amount is converted to cents."""
    data = {field: value.strip() for field, value in values.items()}
    errors = {}
    for field in ("date", "vendor", "amount", "category"):
        if not data[field]:
            errors[field] = f"{field.title()} is required."

    if data["date"]:
        try:
            data["date"] = parse_expense_date(data["date"])
        except ValueError:
            errors["date"] = "Select a valid date."

    if data["amount"]:
        # Bound input before Decimal conversion and reject rounding/exponents.
        if len(data["amount"]) > 20 or not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", data["amount"]):
            errors["amount"] = "Enter a dollar amount with no more than two decimal places (for example, 12.34)."
        else:
            cents = int(Decimal(data["amount"]) * 100)
            if cents <= 0:
                errors["amount"] = "Amount must be greater than zero."
            elif cents > 9223372036854775807:
                errors["amount"] = "Amount is too large."
            else:
                data["amount"] = cents

    if data["category"] and data["category"] not in EXPENSE_CATEGORIES:
        errors["category"] = "Choose one of the supported business categories."

    for field, limit in EXPENSE_TEXT_LIMITS.items():
        if len(values[field]) > limit:
            errors[field] = f"{field.replace('_', ' ').capitalize()} must be {limit} characters or fewer."
        elif "\x00" in values[field]:
            errors[field] = "Remove null characters from this field."

    for field in ("payment_method", "description", "notes"):
        data[field] = data[field] or None
    return errors, data



RECEIPT_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "pdf": "application/pdf"}


def receipt_file(identifier):
    """Accept only generated identifiers, never paths or symlinks."""
    if not identifier or not re.fullmatch(r"[0-9a-f]{32}\.(jpg|jpeg|png|pdf)", identifier):
        return None
    path = Path(app.config["RECEIPT_UPLOAD_DIR"]) / identifier
    return None if path.is_symlink() else path


def remove_receipt(identifier):
    path = receipt_file(identifier)
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            app.logger.exception("Could not remove stored receipt")


def validate_receipt(upload):
    if upload is None or not upload.filename:
        return None, None
    extension = upload.filename.rsplit(".", 1)[-1].lower()
    if extension not in RECEIPT_TYPES:
        return "Choose a JPG, JPEG, PNG, or PDF receipt.", None
    upload.stream.seek(0, 2)
    size = upload.stream.tell()
    upload.stream.seek(0)
    if size > app.config["MAX_RECEIPT_SIZE"]:
        return "Receipt must be 5 MiB or smaller.", None
    header = upload.stream.read(8)
    upload.stream.seek(0)
    matches = (header.startswith(b"\xff\xd8\xff") if extension in ("jpg", "jpeg") else
               header == b"\x89PNG\r\n\x1a\n" if extension == "png" else header.startswith(b"%PDF-"))
    if not matches:
        return "The receipt contents do not match its JPG, PNG, or PDF file type.", None
    return None, extension


@app.errorhandler(413)
def upload_too_large(error):
    return render_template("receipt_error.html"), 413


@app.route("/expenses/<int:id>/receipt")
def view_receipt(id):
    expense = get_expense(id, user_id=g.user["id"])
    path = receipt_file(expense["receipt_path"]) if expense else None
    if path is None or not path.is_file():
        abort(404)
    response = send_file(path, mimetype=RECEIPT_TYPES[path.suffix[1:]],
                         as_attachment=False, download_name="receipt" + path.suffix, max_age=0)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "sandbox"
    response.headers["Cache-Control"] = "private, no-store"
    return response

# ------------------------------------------------------------------ #
# Routes                                                              #
# ------------------------------------------------------------------ #

def dashboard_preview_data():
    """Build a consistent example without reading any account or expense records."""
    reference_date = date(2026, 9, 15)
    sample_expenses = (
        (9, 14, "Studio Supply Co.", "Nail Supplies", 8640),
        (9, 11, "Studio Equipment", "Tools & Equipment", 12900),
        (9, 8, "Clean Studio Supplies", "Sanitation & PPE", 3825),
        (9, 1, "Studio Lease", "Salon Expenses", 45000),
        (8, 25, "Studio Supply Co.", "Nail Supplies", 11450),
        (8, 1, "Studio Lease", "Salon Expenses", 45000),
        (7, 19, "Parcel & Paper", "Office & Shipping Supplies", 6475),
        (7, 1, "Studio Lease", "Salon Expenses", 45000),
        (6, 21, "Business Registration", "Business Fees", 7500),
        (6, 1, "Studio Lease", "Salon Expenses", 45000),
    )
    category_totals = dict.fromkeys(EXPENSE_CATEGORIES, 0)
    month_totals = [0] * 12
    for month, _, _, category, amount in sample_expenses:
        category_totals[category] += amount
        month_totals[month - 1] += amount
    recent_expenses = [
        {"date": reference_date.replace(month=month, day=day).isoformat(),
         "vendor": vendor, "amount": amount, "category": category}
        for month, day, vendor, category, amount in sample_expenses[:5]
    ]
    return {
        "reference_date": reference_date,
        "month_names": tuple(calendar.month_name)[1:],
        "summary": {
            "month_total": month_totals[reference_date.month - 1],
            "year_total": sum(month_totals),
            "expense_count": len(sample_expenses),
            "category_totals": category_totals,
            "month_totals": month_totals,
            "recent_expenses": recent_expenses,
        },
    }


@app.route("/")
def landing():
    if g.user is None:
        return render_template("landing.html", **dashboard_preview_data())
    return dashboard()


@app.route("/dashboard")
def dashboard():
    reference_date = date.today()
    return render_template(
        "dashboard.html", reference_date=reference_date,
        month_names=tuple(calendar.month_name)[1:],
        summary=get_spending_summary(reference_date, EXPENSE_CATEGORIES, user_id=g.user["id"]),
    )


@app.route("/terms")
def terms():
    return render_template("terms.html")


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    values = {"name": "", "email": ""}
    errors = []
    status = 400
    destination = safe_destination(request.values.get("next", ""))
    if request.method == "POST":
        values = {field: request.form.get(field, "").strip() for field in values}
        email = values["email"].casefold()
        password = request.form.get("password", "")
        if not valid_expense_csrf():
            errors.append("Your form session expired. Please submit the form again.")
        if not 1 <= len(values["name"]) <= 200 or any(ord(c) < 32 for c in values["name"]):
            errors.append("Enter your full name (1–200 characters).")
        if not valid_email(email):
            errors.append("Enter a valid email address.")
        if not 8 <= len(password) <= 1024:
            errors.append("Password must be between 8 and 1024 characters.")
        if not errors:
            try:
                user_id = create_user(full_name=values["name"], email=email,
                                      password_hash=generate_password_hash(password))
            except sqlite3.IntegrityError:
                errors.append("An account with this email already exists. Please sign in.")
            except sqlite3.Error:
                # Do not log exceptions with authentication data in local variables.
                errors.append("Your account could not be saved. Please try again shortly.")
                status = 503
            else:
                return start_email_verification(get_user(user_id), destination)
    return render_template("register.html", values=values, error=" ".join(errors),
                           next=destination, **dashboard_preview_data()), status if errors else 200


@app.route("/login", methods=["GET", "POST"])
def login():
    values = {"email": ""}
    error = None
    destination = safe_destination(request.values.get("next", ""))
    if request.method == "POST":
        values["email"] = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        if not valid_expense_csrf():
            error = "Your form session expired. Please submit the form again."
        else:
            user = get_user_by_email(values["email"][:254])
            matches = check_password_hash(user["password_hash"] if user else DUMMY_PASSWORD_HASH,
                                          password if len(password) <= 1024 else "")
            if user and matches and len(values["email"]) <= 254 and len(password) <= 1024:
                if user["verified_at"] is None:
                    return start_email_verification(user, destination)
                authenticate(user["id"])
                return redirect(destination, code=303)
            error = "Invalid email or password."
    return render_template("login.html", values=values, error=error,
                           next=destination, **dashboard_preview_data()), 400 if error else 200


@app.route("/verify-email", methods=["GET", "POST"])
def verify_email():
    pending_id = session.get("pending_user_id")
    if not pending_id or session.get("pending_until", 0) <= int(time()):
        if pending_id:
            session.clear()
        return redirect(url_for("login"))
    user = get_user(pending_id)
    if user is None or user["verified_at"] is not None:
        session.clear()
        return redirect(url_for("login"))

    error = None
    if request.method == "POST":
        if not valid_expense_csrf():
            error = "Your form session expired. Please submit the form again."
        elif request.form.get("action") == "resend":
            error = request_email_code(user)
            if not error:
                flash("A new confirmation code was sent.", "success")
                return redirect(url_for("verify_email"), code=303)
        else:
            code = request.form.get("code", "").strip()
            if not re.fullmatch(r"[0-9]{6}", code):
                error = "Enter the six-digit code from your email."
            else:
                result = verify_email_code(user["id"], email_code_digest(user["id"], code),
                                           int(time()), max_attempts=EMAIL_CODE_MAX_ATTEMPTS)
                if result == "verified":
                    destination = safe_destination(session["pending_next"])
                    authenticate(user["id"])
                    return redirect(destination, code=303)
                error = {
                    "expired": "This code has expired or is unavailable. Request a new code.",
                    "locked": "Too many attempts. Request a new code.",
                    "incorrect": "That code is incorrect.",
                }[result]
    return render_template("verify_email.html", email=user["email"], error=error), 400 if error else 200


# ------------------------------------------------------------------ #
# Add expense                                                         #
# ------------------------------------------------------------------ #

@app.template_filter("expense_date")
def format_expense_date(value):
    """Display an ISO date without changing its stored representation."""
    year, month, day = value.split("-")
    return f"{month}-{day}-{year}"


@app.template_filter("expense_amount")
def format_expense_amount(cents):
    """Format integer cents exactly, including amounts beyond float precision."""
    dollars, remainder = divmod(cents, 100)
    return f"${dollars:,}.{remainder:02d}"


def expense_export(records, filters, *, package=False):
    """Build the shared report and optionally bundle its available receipts."""
    generated_date = date.today()
    output = build_expense_report(records, filters, generated_date,
                                  format_expense_date, format_expense_amount)
    if package:
        output = build_records_package(records, output, receipt_file)
    name = "records" if package else "report"
    extension = "zip" if package else "pdf"
    response = send_file(
        output, mimetype="application/zip" if package else "application/pdf", as_attachment=True,
        download_name=f"expensehq-expense-{name}-{generated_date.isoformat()}.{extension}",
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/expenses")
def expenses():
    return expense_history()


@app.route("/expenses/export")
def export_expenses():
    return expense_history(export="pdf")


@app.route("/expenses/export-records")
def export_records():
    return expense_history(export="records")


def expense_history(*, export=None):
    """Share filter validation and the database query for history and exports."""
    session.setdefault("expense_csrf_token", secrets.token_hex(32))
    filters = {field: request.args.get(field, "")
               for field in ("search", "category", "start_date", "end_date")}
    data = {field: value.strip() for field, value in filters.items()}
    errors = {}
    if data["category"] and data["category"] not in EXPENSE_CATEGORIES:
        errors["category"] = "Choose one of the supported business categories."
    for field in ("start_date", "end_date"):
        if data[field]:
            try:
                data[field] = parse_expense_date(data[field])
            except ValueError:
                errors[field] = "Select a valid date."
    if not errors and data["start_date"] and data["end_date"] and data["start_date"] > data["end_date"]:
        errors["end_date"] = "End Date must be on or after Start Date."
    records = [] if errors else get_expenses(user_id=g.user["id"], **data)
    if export and not errors:
        if records:
            return expense_export(records, data, package=export == "records")
        flash("No expenses to export. Add an expense or adjust your filters.", "info")
        return redirect(url_for("expenses", **filters), code=303)
    return render_template(
        "expenses.html", expenses=records,
        filters=filters, filter_errors=errors, active_filters=any(data.values()),
        categories=EXPENSE_CATEGORIES,
    ), 400 if errors else 200


@app.route("/expenses/add", methods=["GET", "POST"])
def add_expense():
    return expense_form()


def valid_expense_csrf():
    token = request.form.get("csrf_token", "")
    expected = session.get("expense_csrf_token", "")
    return bool(expected) and secrets.compare_digest(token.encode(), expected.encode())


def expense_form(expense=None):
    """Share validation, error handling, and rendering for adding and editing."""
    session.setdefault("expense_csrf_token", secrets.token_hex(32))
    values = {field: "" for field in EXPENSE_FIELDS}
    if expense is not None:
        values = {field: expense[field] or "" for field in EXPENSE_FIELDS}
        dollars, cents = divmod(expense["amount"], 100)
        values["amount"] = f"{dollars}.{cents:02d}"
    errors = {}
    status = 200
    if request.method == "POST":
        values = {field: request.form.get(field, "") for field in EXPENSE_FIELDS}
        errors, data = validate_expense(values)
        if not valid_expense_csrf():
            errors["form"] = "Your form session expired. Please submit the form again."
        uploads = [file for field in ("receipt", "receipt_photo")
                   for file in request.files.getlist(field) if file.filename]
        upload = uploads[0] if uploads else None
        receipt_error, extension = validate_receipt(upload)
        remove = request.form.get("remove_receipt") == "1"
        if len(uploads) > 1:
            errors["receipt"] = "Choose one receipt file or take one photo."
        elif receipt_error:
            errors["receipt"] = receipt_error
        elif remove and extension:
            errors["receipt"] = "Choose either a replacement receipt or Remove receipt, then save again."
        if errors:
            status = 400
        else:
            old_receipt = expense["receipt_path"] if expense else None
            new_receipt = None
            saved = False
            try:
                if extension:
                    new_receipt = secrets.token_hex(16) + "." + extension
                    path = receipt_file(new_receipt)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as destination:
                        upload.save(destination)
                data["receipt_path"] = new_receipt or (None if remove else old_receipt)
                if expense is None:
                    create_expense(user_id=g.user["id"], **data)
                elif not update_expense(expense["id"], user_id=g.user["id"], **data):
                    abort(404)
                saved = True
            except (sqlite3.Error, OSError):
                app.logger.exception("Could not save expense")
                errors["form"] = "Your expense could not be saved. Please try again shortly."
                status = 503
            else:
                if old_receipt and old_receipt != data["receipt_path"]:
                    remove_receipt(old_receipt)
                if expense is not None:
                    flash("Expense updated successfully.", "success")
                    return redirect(url_for("expenses"), code=303)
                flash("Expense saved successfully.", "success")
                return redirect(url_for("add_expense"), code=303)
            finally:
                if new_receipt and not saved:
                    remove_receipt(new_receipt)
    return render_template(
        "add_expense.html", values=values, errors=errors, expense=expense,
        categories=EXPENSE_CATEGORIES, text_limits=EXPENSE_TEXT_LIMITS,
    ), status


@app.route("/expenses/<int:id>/edit", methods=["GET", "POST"])
def edit_expense(id):
    expense = get_expense(id, user_id=g.user["id"])
    if expense is None:
        abort(404)
    return expense_form(expense)


@app.route("/expenses/<int:id>/delete", methods=["POST"])
def delete_expense(id):
    expense = get_expense(id, user_id=g.user["id"])
    if expense is None:
        abort(404)
    if not valid_expense_csrf():
        abort(400, description="Your form session expired. Return to Expenses and try again.")
    try:
        if not delete_expense_record(id, user_id=g.user["id"]):
            abort(404)
    except sqlite3.Error:
        app.logger.exception("Could not delete expense")
        return render_template(
            "expenses.html", expenses=get_expenses(user_id=g.user["id"]),
            categories=EXPENSE_CATEGORIES,
            error="Your expense could not be deleted. Please try again shortly.",
        ), 503
    remove_receipt(expense["receipt_path"])
    flash("Expense deleted successfully.", "success")
    return redirect(url_for("expenses"), code=303)


# ------------------------------------------------------------------ #
# Account routes                                                      #
# ------------------------------------------------------------------ #

@app.route("/logout", methods=["POST"])
def logout():
    if not valid_expense_csrf():
        abort(400, description="Your form session expired. Please try again.")
    session.clear()
    return redirect(url_for("landing"), code=303)


@app.route("/profile")
def profile():
    return "Profile page — coming in Step 4"


if __name__ == "__main__":
    app.run(debug=True, port=5001)

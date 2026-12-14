"""PayChase: invoices that chase themselves."""
import asyncio
import contextvars
import datetime as dt
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, quote, urlsplit

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, PlainTextResponse
from starlette.middleware.sessions import SessionMiddleware
from pydantic import BaseModel, Field
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

load_dotenv()

ENVIRONMENT = os.getenv("ENVIRONMENT", "development").strip().lower()
IS_PRODUCTION = ENVIRONMENT == "production"
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
USE_POSTGRES = bool(DATABASE_URL)
BASE_URL = (
    os.getenv("BASE_URL")
    or os.getenv("RENDER_EXTERNAL_URL")
    or "http://localhost:8000"
).rstrip("/")
DB_PATH = os.getenv("DB_PATH", "paychase.db")
CRON_KEY = os.getenv("CRON_KEY", "")
SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_urlsafe(32)
DATABASE_ERRORS = (sqlite3.Error,) if psycopg is None else (sqlite3.Error, psycopg.Error)
REMINDER_OFFSETS = [-2, 0, 3, 7, 14]  # days relative to due date
esc = html.escape
_base_url = urlsplit(BASE_URL)
MCP_ALLOWED_HOSTS = ["localhost:*", "127.0.0.1:*", "[::1]:*", "testserver"]
MCP_ALLOWED_ORIGINS = [
    "http://localhost:*",
    "http://127.0.0.1:*",
    "http://[::1]:*",
    "https://claude.ai",
    "https://app.claude.ai",
]
if not IS_PRODUCTION:
    MCP_ALLOWED_HOSTS.append("testserver")
if _base_url.netloc and _base_url.netloc not in MCP_ALLOWED_HOSTS:
    MCP_ALLOWED_HOSTS.append(_base_url.netloc)
if _base_url.netloc and ":" not in _base_url.netloc:
    MCP_ALLOWED_HOSTS.append(f"{_base_url.netloc}:*")
if _base_url.scheme and _base_url.netloc:
    _base_origin = f"{_base_url.scheme}://{_base_url.netloc}"
    if _base_origin not in MCP_ALLOWED_ORIGINS:
        MCP_ALLOWED_ORIGINS.append(_base_origin)
    if ":" not in _base_url.netloc:
        MCP_ALLOWED_ORIGINS.append(f"{_base_origin}:*")

if IS_PRODUCTION:
    missing = [
        name for name, value in (
            ("DATABASE_URL", DATABASE_URL),
            ("SECRET_KEY", os.getenv("SECRET_KEY", "")),
            ("CRON_KEY", CRON_KEY),
            ("DEMO_EMAIL", os.getenv("DEMO_EMAIL", "")),
            ("DEMO_PASSWORD", os.getenv("DEMO_PASSWORD", "")),
        ) if not value
    ]
    if missing:
        raise RuntimeError("Missing required production environment variables: " + ", ".join(missing))
    if len(os.environ["SECRET_KEY"]) < 32 or len(CRON_KEY) < 32:
        raise RuntimeError("SECRET_KEY and CRON_KEY must each be at least 32 characters in production")
    if not BASE_URL.startswith("https://"):
        raise RuntimeError("BASE_URL must use HTTPS in production")

# ---------------------------------------------------------------- database
def db():
    if USE_POSTGRES:
        if psycopg is None or dict_row is None:
            raise RuntimeError("PostgreSQL support requires the psycopg driver")
        c = psycopg.connect(DATABASE_URL, row_factory=dict_row)
    else:
        c = sqlite3.connect(DB_PATH, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=30000")
    return c

def adapt_sql(sql):
    return sql.replace("?", "%s") if USE_POSTGRES else sql

def q(sql, args=(), one=False):
    c = db()
    try:
        cur = c.execute(adapt_sql(sql), args)
        if cur.description is None:
            rows = None if one else []
        else:
            rows = cur.fetchone() if one else cur.fetchall()
        c.commit()
        return rows
    finally:
        c.close()

def init_db():
    user_id_type = "BIGSERIAL PRIMARY KEY" if USE_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"
    invoice_id_type = user_id_type
    user_ref_type = "BIGINT" if USE_POSTGRES else "INTEGER"
    q(f"""CREATE TABLE IF NOT EXISTS users(
        id {user_id_type}, email TEXT UNIQUE NOT NULL, pw TEXT NOT NULL,
        token_hash TEXT UNIQUE)""")
    q(f"""CREATE TABLE IF NOT EXISTS invoices(
        id {invoice_id_type}, user_id {user_ref_type} NOT NULL REFERENCES users(id),
        public_id TEXT UNIQUE NOT NULL, client_name TEXT NOT NULL,
        client_email TEXT NOT NULL, items TEXT NOT NULL, currency TEXT NOT NULL,
        due_date TEXT NOT NULL, notes TEXT, status TEXT NOT NULL DEFAULT 'draft',
        created_at TEXT NOT NULL, sent_at TEXT, paid_at TEXT,
        reminders_sent INTEGER NOT NULL DEFAULT 0)""")

    conn = db()
    try:
        if USE_POSTGRES:
            columns = {
                row["column_name"] for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name='users'"
                ).fetchall()
            }
        else:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "token_hash" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN token_hash TEXT")
            columns.add("token_hash")
        if "token" in columns:
            legacy_tokens = conn.execute(
                "SELECT id, token FROM users WHERE token IS NOT NULL AND token <> ''"
            ).fetchall()
            update_token = "UPDATE users SET token_hash=?, token=NULL WHERE id=?"
            if USE_POSTGRES:
                update_token = update_token.replace("?", "%s")
            for row in legacy_tokens:
                conn.execute(
                    update_token,
                    (hash_token(row["token"]), row["id"]),
                )
        conn.commit()
    finally:
        conn.close()
    q("CREATE INDEX IF NOT EXISTS invoices_user_id_idx ON invoices(user_id)")

    email = os.getenv("DEMO_EMAIL", "").strip().lower()
    password = os.getenv("DEMO_PASSWORD", "")
    if bool(email) != bool(password):
        raise RuntimeError("Set both DEMO_EMAIL and DEMO_PASSWORD to initialize the login account")
    if not q("SELECT id FROM users WHERE email=?", (email,), one=True):
        if email and password:
            if IS_PRODUCTION and len(password) < 12:
                raise RuntimeError("DEMO_PASSWORD must be at least 12 characters in production")
            q("INSERT INTO users(email,pw,token_hash) VALUES(?,?,?)",
              (email, hash_pw(password), None))

def hash_pw(p):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", p.encode(), salt, 600_000)
    return f"pbkdf2_sha256$600000${salt.hex()}${digest.hex()}"

def verify_pw(password, stored):
    parts = stored.split("$")
    if len(parts) == 4 and parts[0] == "pbkdf2_sha256":
        try:
            iterations = int(parts[1])
            salt = bytes.fromhex(parts[2])
            expected = bytes.fromhex(parts[3])
        except ValueError:
            return False, False
        if not 100_000 <= iterations <= 2_000_000:
            return False, False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
        return secrets.compare_digest(actual, expected), iterations < 600_000

    legacy = hashlib.pbkdf2_hmac("sha256", password.encode(), b"paychase-salt", 120_000).hex()
    valid = secrets.compare_digest(legacy, stored)
    return valid, valid

def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()

# ---------------------------------------------------------------- helpers
def today(): return dt.date.today()
def money(cur, amt): return f"{cur} {amt:,.2f}"

def inv(r):
    items = json.loads(r["items"])
    total = sum(i["qty"] * i["price"] for i in items)
    status = r["status"]
    if status == "sent" and r["due_date"] < today().isoformat():
        status = "overdue"
    return {**dict(r), "items": items, "total": total, "display": status}

def get_inv(uid, iid):
    r = q("SELECT * FROM invoices WHERE id=? AND user_id=?", (iid, uid), one=True)
    return inv(r) if r else None

def send_email(to, subject, body):
    key = os.getenv("RESEND_API_KEY")
    if not key:
        if IS_PRODUCTION:
            raise RuntimeError("Email delivery is not configured")
        print("Email delivery skipped because RESEND_API_KEY is unset")
        return
    response = httpx.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {key}"},
        json={"from": os.getenv("FROM_EMAIL", "PayChase <onboarding@resend.dev>"),
              "to": [to], "subject": subject, "text": body},
        timeout=20,
    )
    response.raise_for_status()

def public_url(i): return f"{BASE_URL}/i/{i['public_id']}"

def email_invoice(i, reminder=False):
    word = "Reminder: invoice" if reminder else "Invoice"
    send_email(i["client_email"],
               f"{word} from {i['client_name']} - {money(i['currency'], i['total'])} due {i['due_date']}",
               f"Hi {i['client_name']},\n\nThis is a {'friendly reminder about' if reminder else 'new'} "
               f"invoice for {money(i['currency'], i['total'])}, due {i['due_date']}.\n\n"
               f"View and pay here: {public_url(i)}\n\nThank you!")

def run_reminders():
    n = 0
    for r in q("SELECT * FROM invoices WHERE status='sent'"):
        i = inv(r)
        due = dt.date.fromisoformat(i["due_date"])
        passed = sum(1 for o in REMINDER_OFFSETS if today() >= due + dt.timedelta(days=o))
        if passed > i["reminders_sent"]:
            email_invoice(i, reminder=True)
            q("UPDATE invoices SET reminders_sent=? WHERE id=?", (passed, i["id"]))
            n += 1
    return n

def parse_items(text):
    items = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3 or not parts[0]:
            raise ValueError(f"Line {line_number}: use description | quantity | price")
        try:
            quantity, price = float(parts[1]), float(parts[2])
        except ValueError as exc:
            raise ValueError(f"Line {line_number}: quantity and price must be numbers") from exc
        if not math.isfinite(quantity) or quantity <= 0:
            raise ValueError(f"Line {line_number}: quantity must be greater than zero")
        if not math.isfinite(price) or price < 0:
            raise ValueError(f"Line {line_number}: price must be zero or greater")
        items.append({"description": parts[0], "qty": quantity, "price": price})
    if not items:
        raise ValueError("Add at least one invoice item")
    if len(items) > 100:
        raise ValueError("An invoice can contain at most 100 items")
    return items

def validate_email(email):
    value = email.strip()
    if len(value) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        raise ValueError("Enter a valid client email address")
    return value

def validate_due_date(value):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Due date must use YYYY-MM-DD format")
    try:
        dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Enter a valid calendar date") from exc
    return value

def validate_invoice(client_name, client_email, items, due_date, currency):
    client_name = client_name.strip()
    if not client_name or len(client_name) > 200:
        raise ValueError("Client name must be between 1 and 200 characters")
    if not items or len(items) > 100:
        raise ValueError("An invoice must contain between 1 and 100 items")
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Currency must be a three-letter uppercase code")
    for item in items:
        description = item.description.strip()
        if not description or len(description) > 250:
            raise ValueError("Each item description must be between 1 and 250 characters")
        if not math.isfinite(item.qty) or item.qty <= 0:
            raise ValueError("Item quantity must be greater than zero")
        if not math.isfinite(item.price) or item.price < 0:
            raise ValueError("Item price must be zero or greater")
    total = sum(item.qty * item.price for item in items)
    if not math.isfinite(total):
        raise ValueError("Invoice total is too large")
    return client_name, validate_email(client_email), validate_due_date(due_date)

# ---------------------------------------------------------------- MCP server
current_user = contextvars.ContextVar("current_user", default=None)

mcp = FastMCP(
    "PayChase", stateless_http=True, json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=MCP_ALLOWED_HOSTS,
        allowed_origins=MCP_ALLOWED_ORIGINS,
    ),
    instructions=("PayChase hosts invoices and auto-chases payment. Extract line items, client "
                  "and due date from whatever the user gives you (chat, pasted emails, PDFs, photos), "
                  "call create_invoice, then tell the user the edit link so they can review before sending."),
)

class Item(BaseModel):
    description: str = Field(min_length=1, max_length=250)
    qty: float = Field(default=1, gt=0, allow_inf_nan=False)
    price: float = Field(ge=0, allow_inf_nan=False)

def summary(i):
    return (f"#{i['id']} {i['client_name']} <{i['client_email']}> | {money(i['currency'], i['total'])} | "
            f"due {i['due_date']} | {i['display']}\n  edit: {BASE_URL}/app/invoices/{i['id']}\n"
            f"  client link: {public_url(i)}")

@mcp.tool()
def create_invoice(client_name: str, client_email: str, items: list[Item],
                   due_date: str, currency: str = "INR", notes: str = "") -> str:
    """Create a DRAFT invoice. due_date must be YYYY-MM-DD. Returns the edit and client links."""
    client_name, client_email, due_date = validate_invoice(
        client_name, client_email, items, due_date, currency
    )
    if len(notes) > 5000:
        raise ValueError("Notes must be 5000 characters or fewer")
    uid = current_user.get()
    if uid is None:
        raise RuntimeError("MCP user authentication is required")
    c = db()
    insert = (
        "INSERT INTO invoices(user_id,public_id,client_name,client_email,items,currency,due_date,notes,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)"
    )
    params = (
        uid, secrets.token_urlsafe(16), client_name, client_email,
        json.dumps([x.model_dump() for x in items]), currency, due_date, notes, today().isoformat()
    )
    try:
        if USE_POSTGRES:
            cur = c.execute(adapt_sql(insert) + " RETURNING id", params)
            iid = cur.fetchone()["id"]
        else:
            cur = c.execute(insert, params)
            iid = cur.lastrowid
        c.commit()
    finally:
        c.close()
    return "Draft created.\n" + summary(get_inv(uid, iid))

@mcp.tool()
def list_invoices(status: str = "") -> str:
    """List invoices. Optional status filter: draft, sent, overdue, paid."""
    allowed = {"", "draft", "sent", "overdue", "paid"}
    if status not in allowed:
        raise ValueError("Status must be draft, sent, overdue, or paid")
    uid = current_user.get()
    if uid is None:
        raise RuntimeError("MCP user authentication is required")
    rows = [inv(r) for r in q("SELECT * FROM invoices WHERE user_id=? ORDER BY id DESC", (uid,))]
    if status:
        rows = [r for r in rows if r["display"] == status]
    return "\n".join(summary(r) for r in rows) or "No invoices."

@mcp.tool()
def update_invoice(invoice_id: int, client_name: str | None = None,
                   client_email: str | None = None, due_date: str | None = None,
                   notes: str | None = None, items: list[Item] | None = None) -> str:
    """Update fields of an invoice. Only pass the fields to change."""
    uid = current_user.get()
    if uid is None:
        raise RuntimeError("MCP user authentication is required")
    i = get_inv(uid, invoice_id)
    if not i:
        raise ValueError("Invoice not found")
    if all(value is None for value in (client_name, client_email, due_date, notes, items)):
        raise ValueError("Provide at least one field to update")
    next_name = client_name.strip() if client_name is not None else i["client_name"]
    if not next_name or len(next_name) > 200:
        raise ValueError("Client name must be between 1 and 200 characters")
    next_email = validate_email(client_email) if client_email is not None else i["client_email"]
    next_due_date = validate_due_date(due_date) if due_date is not None else i["due_date"]
    next_notes = notes if notes is not None else i["notes"]
    if next_notes is not None and len(next_notes) > 5000:
        raise ValueError("Notes must be 5000 characters or fewer")
    next_items = items if items is not None else [Item(**item) for item in i["items"]]
    validate_invoice(next_name, next_email, next_items, next_due_date, i["currency"])
    q("UPDATE invoices SET client_name=?,client_email=?,due_date=?,notes=?,items=? WHERE id=? AND user_id=?",
      (next_name, next_email, next_due_date, next_notes,
       json.dumps([x.model_dump() for x in next_items]), invoice_id, uid))
    return "Updated.\n" + summary(get_inv(uid, invoice_id))

@mcp.tool()
def send_invoice(invoice_id: int) -> str:
    """Email the invoice link to the client and start automatic payment reminders."""
    uid = current_user.get()
    i = get_inv(uid, invoice_id) if uid is not None else None
    if not i:
        raise ValueError("Invoice not found")
    if i["display"] == "paid":
        raise ValueError("Paid invoices cannot be sent")
    email_invoice(i)
    q("UPDATE invoices SET status='sent', sent_at=? WHERE id=? AND user_id=?",
      (dt.datetime.now(dt.timezone.utc).isoformat(), invoice_id, uid))
    return f"Sent to {i['client_email']}. Reminders will follow automatically until it is marked paid."

@mcp.tool()
def mark_paid(invoice_id: int) -> str:
    """Mark an invoice as paid and stop reminders."""
    uid = current_user.get()
    if uid is None or not get_inv(uid, invoice_id):
        raise ValueError("Invoice not found")
    q("UPDATE invoices SET status='paid', paid_at=? WHERE id=? AND user_id=?",
      (dt.datetime.now(dt.timezone.utc).isoformat(), invoice_id, uid))
    return "Marked as paid. Reminders stopped."

mcp_app = mcp.streamable_http_app()  # serves /mcp

# ---------------------------------------------------------------- web app
@asynccontextmanager
async def lifespan(_):
    init_db()

    async def loop():
        while True:
            try:
                await asyncio.to_thread(run_reminders)
            except DATABASE_ERRORS + (httpx.HTTPError, RuntimeError):
                logging.exception("Reminder run failed")
            await asyncio.sleep(3600)

    task = asyncio.create_task(loop())
    async with mcp.session_manager.run():
        try:
            yield
        finally:
            task.cancel()

api = FastAPI(lifespan=lifespan)
api.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    https_only=IS_PRODUCTION,
    same_site="lax",
)

@api.get("/health")
def health():
    try:
        q("SELECT 1", one=True)
    except DATABASE_ERRORS:
        logging.exception("Database health check failed")
        return JSONResponse({"status": "unhealthy"}, status_code=503)
    return {"status": "ok"}

CSS = """body{font-family:system-ui,sans-serif;max-width:860px;margin:32px auto;padding:0 16px;color:#111}
table{width:100%;border-collapse:collapse}td,th{padding:8px;border-bottom:1px solid #eee;text-align:left}
input,textarea{width:100%;padding:8px;margin:4px 0 12px;box-sizing:border-box;font:inherit}
button,.btn{background:#4f46e5;color:#fff;border:0;padding:9px 16px;border-radius:8px;cursor:pointer;text-decoration:none;display:inline-block}
.b{display:inline-block;padding:2px 10px;border-radius:99px;font-size:12px;background:#eee}
.paid{background:#d1fae5}.overdue{background:#fee2e2}.sent{background:#dbeafe}
.box{background:#f4f4f8;padding:12px;border-radius:8px;font-size:14px;word-break:break-all}
.table-wrap{overflow-x:auto}table{min-width:620px}
@media(max-width:600px){body{margin:18px auto;padding:0 12px}h1{font-size:1.55rem}
button,.btn{min-height:44px}.table-wrap{margin:0 -12px;padding:0 12px}}"""

def page(title, body):
    return HTMLResponse(f"<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
                        f"<title>{esc(title)}</title><style>{CSS}</style>{body}")

def uid_of(request): return request.session.get("uid")

def csrf_for(request):
    token = request.session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf_token"] = token
    return token

def valid_csrf(request, token):
    expected = request.session.get("csrf_token", "")
    return bool(expected and token and hmac.compare_digest(str(token), expected))

def csrf_input(token):
    return f"<input type=hidden name=csrf_token value='{esc(token)}'>"

@api.get("/")
def root(): return RedirectResponse("/app")

@api.get("/login")
def login_form(request: Request, err: str = ""):
    message = "Wrong email or password" if err else ""
    return page(
        "Login",
        f"<h1>PayChase</h1><p role=alert>{message}</p>"
        f"<form method=post>{csrf_input(csrf_for(request))}"
        "<label>Email<input name=email type=email autocomplete=email required></label>"
        "<label>Password<input name=password type=password autocomplete=current-password required></label>"
        "<button>Log in</button></form>",
    )

@api.post("/login")
async def login(request: Request):
    f = await request.form()
    if not valid_csrf(request, f.get("csrf_token")):
        return PlainTextResponse("Invalid or missing CSRF token", 403)
    email = str(f.get("email", "")).strip().lower()
    password = str(f.get("password", ""))
    u = q("SELECT id,pw FROM users WHERE email=?", (email,), one=True)
    valid, needs_rehash = verify_pw(password, u["pw"]) if u else (False, False)
    if not valid:
        return RedirectResponse("/login?err=1", 303)
    if needs_rehash:
        q("UPDATE users SET pw=? WHERE id=?", (hash_pw(password), u["id"]))
    request.session.clear()
    request.session["uid"] = u["id"]
    return RedirectResponse("/app", 303)

@api.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", 303)

@api.get("/app")
def dashboard(request: Request):
    uid = uid_of(request)
    if not uid:
        return RedirectResponse("/login", 303)
    rows = [inv(r) for r in q("SELECT * FROM invoices WHERE user_id=? ORDER BY id DESC", (uid,))]
    tr = "".join(f"<tr><td>#{r['id']}</td><td>{esc(r['client_name'])}</td><td>{esc(money(r['currency'], r['total']))}</td>"
                 f"<td>{r['due_date']}</td><td><span class='b {r['display']}'>{r['display']}</span></td>"
                 f"<td><a href='/app/invoices/{r['id']}'>Open</a></td></tr>" for r in rows)
    return page(
        "Dashboard",
        "<h1>Invoices</h1><p><a href=/logout>Log out</a></p>"
        "<p>Connect Claude using a one-time MCP token:</p>"
        f"<form method=post action=/app/mcp-token>{csrf_input(csrf_for(request))}"
        "<button>Generate MCP connection token</button></form>"
        f"<p>MCP endpoint: <code>{esc(BASE_URL)}/mcp</code></p>"
        f"<div class=table-wrap><table><thead><tr><th>ID</th><th>Client</th><th>Total</th>"
        f"<th>Due</th><th>Status</th><th></th></tr></thead><tbody>"
        f"{tr or '<tr><td colspan=6>No invoices yet. Ask Claude to create one.'}</tbody></table></div>",
    )

@api.post("/app/mcp-token")
async def generate_mcp_token(request: Request):
    uid = uid_of(request)
    if not uid:
        return RedirectResponse("/login", 303)
    form = await request.form()
    if not valid_csrf(request, form.get("csrf_token")):
        return PlainTextResponse("Invalid or missing CSRF token", 403)
    token = secrets.token_urlsafe(32)
    q("UPDATE users SET token_hash=? WHERE id=?", (hash_token(token), uid))
    connector_url = f"{BASE_URL}/mcp?token={quote(token, safe='')}"
    response = page(
        "MCP token",
        "<h1>Claude MCP connection token</h1>"
        "<p>Copy this URL now. It will not be shown again; generating another token invalidates this one.</p>"
        f"<div class=box>{esc(connector_url)}</div><p><a href=/app>Return to invoices</a></p>",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response

def edit_page_content(i, iid, csrf_token, error="", values=None):
    values = values or {}
    client_name = values.get("client_name", i["client_name"])
    client_email = values.get("client_email", i["client_email"])
    due_date = values.get("due_date", i["due_date"])
    notes = values.get("notes", i["notes"] or "")
    lines = values.get(
        "items",
        "\n".join(f"{x['description']} | {x['qty']:g} | {x['price']:g}" for x in i["items"]),
    )
    error_html = f"<p role=alert>{esc(error)}</p>" if error else ""
    return page(
        f"Invoice #{iid}",
        f"<p><a href=/app>← Back</a></p><h1>Invoice #{iid} "
        f"<span class='b {i['display']}'>{i['display']}</span></h1>{error_html}"
        f"""<form method=post action=/app/invoices/{iid}>{csrf_input(csrf_token)}
<label>Client name<input name=client_name value="{esc(client_name)}" required maxlength=200></label>
<label>Client email<input name=client_email type=email value="{esc(client_email)}" required></label>
<label>Due date (YYYY-MM-DD)<input name=due_date value="{esc(due_date)}" required></label>
<label>Items (one per line: description | qty | price)<textarea name=items rows=5 required>{esc(lines)}</textarea></label>
<label>Notes<textarea name=notes rows=2 maxlength=5000>{esc(notes)}</textarea></label>
<button>Save</button></form><p>Total: <b>{esc(money(i['currency'], i['total']))}</b></p>
<form method=post action=/app/invoices/{iid}/send style=display:inline>{csrf_input(csrf_token)}<button>Send to client</button></form>
<form method=post action=/app/invoices/{iid}/paid style=display:inline>{csrf_input(csrf_token)}<button style=background:#059669>Mark paid</button></form>
<p>Client link: <a href="{esc(public_url(i))}">{esc(public_url(i))}</a></p>""",
    )

@api.get("/app/invoices/{iid}")
def edit_page(request: Request, iid: int):
    uid = uid_of(request)
    if not uid:
        return RedirectResponse("/login", 303)
    i = get_inv(uid, iid)
    if not i:
        return PlainTextResponse("Invoice not found", 404)
    return edit_page_content(i, iid, csrf_for(request))

@api.post("/app/invoices/{iid}")
async def save(request: Request, iid: int):
    uid = uid_of(request)
    if not uid:
        return RedirectResponse("/login", 303)
    i = get_inv(uid, iid)
    if not i:
        return PlainTextResponse("Invoice not found", 404)
    f = await request.form()
    if not valid_csrf(request, f.get("csrf_token")):
        return PlainTextResponse("Invalid or missing CSRF token", 403)
    values = {key: str(f.get(key, "")) for key in ("client_name", "client_email", "due_date", "items", "notes")}
    try:
        items = parse_items(values["items"])
        client_name, client_email, due_date = validate_invoice(
            values["client_name"], values["client_email"],
            [Item(**item) for item in items], values["due_date"], i["currency"],
        )
        if len(values["notes"]) > 5000:
            raise ValueError("Notes must be 5000 characters or fewer")
    except ValueError as exc:
        return HTMLResponse(
            edit_page_content(i, iid, csrf_for(request), str(exc), values).body,
            status_code=400,
        )
    q("UPDATE invoices SET client_name=?,client_email=?,due_date=?,items=?,notes=? WHERE id=? AND user_id=?",
      (client_name, client_email, due_date, json.dumps(items), values["notes"], iid, uid))
    return RedirectResponse(f"/app/invoices/{iid}", 303)

@api.post("/app/invoices/{iid}/send")
async def send_btn(request: Request, iid: int):
    uid = uid_of(request)
    i = get_inv(uid, iid) if uid else None
    if not uid:
        return RedirectResponse("/login", 303)
    if not i:
        return PlainTextResponse("Invoice not found", 404)
    form = await request.form()
    if not valid_csrf(request, form.get("csrf_token")):
        return PlainTextResponse("Invalid or missing CSRF token", 403)
    try:
        email_invoice(i)
    except (httpx.HTTPError, RuntimeError):
        logging.exception("Invoice email delivery failed")
        error_page = edit_page_content(
            i, iid, csrf_for(request),
            "Email delivery failed. Check email configuration and try again.",
        )
        error_page.status_code = 503
        return error_page
    q("UPDATE invoices SET status='sent', sent_at=? WHERE id=? AND user_id=?",
      (dt.datetime.now(dt.timezone.utc).isoformat(), iid, uid))
    return RedirectResponse(f"/app/invoices/{iid}", 303)

@api.post("/app/invoices/{iid}/paid")
async def paid_btn(request: Request, iid: int):
    uid = uid_of(request)
    if not uid:
        return RedirectResponse("/login", 303)
    if not get_inv(uid, iid):
        return PlainTextResponse("Invoice not found", 404)
    form = await request.form()
    if not valid_csrf(request, form.get("csrf_token")):
        return PlainTextResponse("Invalid or missing CSRF token", 403)
    q("UPDATE invoices SET status='paid', paid_at=? WHERE id=? AND user_id=?",
      (dt.datetime.now(dt.timezone.utc).isoformat(), iid, uid))
    return RedirectResponse(f"/app/invoices/{iid}", 303)

@api.get("/i/{public_id}")
def public_invoice(public_id: str):
    r = q("SELECT * FROM invoices WHERE public_id=?", (public_id,), one=True)
    if not r or r["status"] == "draft": return PlainTextResponse("Invoice not found", 404)
    i = inv(r)
    rows = "".join(f"<tr><td>{esc(x['description'])}</td><td>{x['qty']:g}</td><td>{esc(money(i['currency'], x['price']))}</td>"
                   f"<td>{esc(money(i['currency'], x['qty'] * x['price']))}</td></tr>" for x in i["items"])
    upi = os.getenv("UPI_ID")
    pay = ""
    if i["display"] != "paid" and upi and i["currency"] == "INR":
        encoded_upi = quote(upi, safe="@._-")
        pay = f"<p><a class=btn href='upi://pay?pa={encoded_upi}&am={i['total']:.2f}&cu=INR&tn=Invoice%20{i['id']}'>Pay now (UPI)</a></p>"
    return page(f"Invoice #{i['id']}", f"<h1>Invoice #{i['id']} <span class='b {i['display']}'>{i['display'].upper()}</span></h1>"
                f"<p>Billed to: <b>{esc(i['client_name'])}</b><br>Due: <b>{i['due_date']}</b></p>"
                f"<table><tr><th>Item<th>Qty<th>Price<th>Amount</tr>{rows}</table>"
                f"<h2>Total: {esc(money(i['currency'], i['total']))}</h2><p>{esc(i['notes'] or '')}</p>{pay}")

@api.get("/cron/run")
def cron(request: Request):
    key = getattr(request.state, "cron_key", "")
    authorization = request.headers.get("authorization", "")
    if not key and authorization.lower().startswith("bearer "):
        key = authorization[7:].strip()
    if not CRON_KEY or not hmac.compare_digest(key, CRON_KEY):
        return PlainTextResponse("forbidden", 403)
    return {"reminders_sent": run_reminders()}

api.mount("/", mcp_app)  # must be last: serves /mcp

# ---------------------------------------------------------------- MCP token auth
class TokenAuth:
    def __init__(self, app): self.app = app
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] in {"/mcp", "/cron/run"}:
            query = parse_qs(scope["query_string"].decode())
            if scope["path"] == "/cron/run":
                scope.setdefault("state", {})["cron_key"] = (query.get("key") or [""])[0]
                scope["query_string"] = b""
                await self.app(scope, receive, send)
                return

            token = (query.get("token") or [""])[0]
            scope["query_string"] = b""
            if not token:
                h = dict(scope["headers"]).get(b"authorization", b"").decode()
                if h.lower().startswith("bearer "):
                    token = h[7:].strip()
            u = q("SELECT id FROM users WHERE token_hash=?", (hash_token(token),), one=True) if token else None
            if not u:
                await PlainTextResponse("Invalid or missing token", 401)(scope, receive, send)
                return
            t = current_user.set(u["id"])
            try: await self.app(scope, receive, send)
            finally: current_user.reset(t)
        else:
            await self.app(scope, receive, send)

app = TokenAuth(api)

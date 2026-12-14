import datetime as dt
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.update({
    "ENVIRONMENT": "development",
    "DATABASE_URL": "",
    "BASE_URL": "http://testserver",
    "SECRET_KEY": secrets.token_urlsafe(32),
    "CRON_KEY": "",
    "DEMO_EMAIL": "paychase-test@example.test",
    "DEMO_PASSWORD": secrets.token_urlsafe(24),
})
_test_directory = tempfile.TemporaryDirectory()
os.environ["DB_PATH"] = os.path.join(_test_directory.name, "test.db")

from fastapi.testclient import TestClient

import app as paychase

logging.getLogger("httpx").setLevel(logging.WARNING)


class PayChaseIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(paychase.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def test_postgres_command_without_rows_does_not_fetch(self):
        connection = Mock()
        connection.execute.return_value.description = None

        with patch.object(paychase, "USE_POSTGRES", True), \
                patch.object(paychase, "db", return_value=connection):
            self.assertEqual(paychase.q("CREATE TABLE example (id INTEGER)"), [])

        connection.execute.return_value.fetchall.assert_not_called()
        connection.execute.return_value.fetchone.assert_not_called()
        connection.commit.assert_called_once()
        connection.close.assert_called_once()

    def test_postgres_invoice_insert_adapts_placeholders(self):
        connection = Mock()
        connection.execute.return_value.fetchone.return_value = {"id": 42}
        user_token = paychase.current_user.set(7)
        try:
            with patch.object(paychase, "USE_POSTGRES", True), \
                    patch.object(paychase, "db", return_value=connection), \
                    patch.object(paychase, "get_inv", return_value={"id": 42}), \
                    patch.object(paychase, "summary", return_value="invoice"):
                result = paychase.create_invoice(
                    "Test Client",
                    "qa@example.test",
                    [paychase.Item(description="QA", qty=1, price=1)],
                    "2027-01-15",
                )
        finally:
            paychase.current_user.reset(user_token)

        statement, parameters = connection.execute.call_args.args
        self.assertIn("RETURNING id", statement)
        self.assertIn("%s", statement)
        self.assertNotIn("?", statement)
        self.assertEqual(len(parameters), 9)
        self.assertIn("Draft created.", result)
        connection.commit.assert_called_once()
        connection.close.assert_called_once()

    def setUp(self):
        paychase.q("DELETE FROM invoices")
        self.assertEqual(self.client.post("/login", data={
            "email": os.environ["DEMO_EMAIL"],
            "password": os.environ["DEMO_PASSWORD"],
        }, follow_redirects=False).status_code, 403)
        login_page = self.client.get("/login")
        csrf = re.search(r"name=csrf_token value='([^']+)'", login_page.text)
        self.assertIsNotNone(csrf)
        login = self.client.post("/login", data={
            "email": os.environ["DEMO_EMAIL"],
            "password": os.environ["DEMO_PASSWORD"],
            "csrf_token": csrf.group(1),
        }, follow_redirects=False)
        self.assertEqual(login.status_code, 303)
        dashboard = self.client.get("/app")
        csrf = re.search(
            r"action=/app/mcp-token><input type=hidden name=csrf_token value='([^']+)'",
            dashboard.text,
        )
        self.assertIsNotNone(csrf)
        self.csrf_token = csrf.group(1)
        token_response = self.client.post(
            "/app/mcp-token", data={"csrf_token": self.csrf_token}
        )
        self.assertEqual(token_response.status_code, 200)
        match = re.search(r"/mcp\?token=([^<]+)", token_response.text)
        self.assertIsNotNone(match)
        self.token = match.group(1)

    def mcp(self, request_id, method, params):
        return self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )

    def call_tool(self, request_id, name, arguments):
        response = self.mcp(request_id, "tools/call", {"name": name, "arguments": arguments})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    def test_auth_health_validation_and_all_mcp_tools(self):
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})
        self.assertEqual(self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        ).status_code, 401)

        conn = paychase.db()
        user = conn.execute("SELECT pw,token_hash FROM users WHERE email=?",
                             (os.environ["DEMO_EMAIL"],)).fetchone()
        conn.close()
        self.assertTrue(user["pw"].startswith("pbkdf2_sha256$600000$"))
        self.assertEqual(user["token_hash"], paychase.hash_token(self.token))

        tools = self.mcp(2, "tools/list", {})
        self.assertEqual(tools.status_code, 200, tools.text)
        self.assertEqual(
            {tool["name"] for tool in tools.json()["result"]["tools"]},
            {"create_invoice", "list_invoices", "update_invoice", "send_invoice", "mark_paid"},
        )
        query_auth = self.client.post(
            f"/mcp?token={self.token}",
            json={"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        )
        self.assertEqual(query_auth.status_code, 200, query_auth.text)

        bad_date = self.call_tool(3, "create_invoice", {
            "client_name": "Invalid Date",
            "client_email": "billing@example.test",
            "items": [{"description": "Work", "qty": 1, "price": 25}],
            "due_date": "2026-02-31",
        })
        self.assertTrue(bad_date["isError"])
        bad_amount = self.call_tool(10, "create_invoice", {
            "client_name": "Invalid Amount",
            "client_email": "billing@example.test",
            "items": [{"description": "Work", "qty": 1, "price": -1}],
            "due_date": (dt.date.today() + dt.timedelta(days=14)).isoformat(),
        })
        self.assertTrue(bad_amount["isError"])

        due_date = (dt.date.today() + dt.timedelta(days=14)).isoformat()
        created = self.call_tool(4, "create_invoice", {
            "client_name": "MCP Integration Client",
            "client_email": "billing@example.test",
            "items": [{"description": "Design", "qty": 2, "price": 75}],
            "due_date": due_date,
            "currency": "INR",
        })
        self.assertIn("Draft created", created["content"][0]["text"])
        invoice_id = paychase.q(
            "SELECT id FROM invoices WHERE client_name=?",
            ("MCP Integration Client",),
            one=True,
        )["id"]

        invalid_form = self.client.post(f"/app/invoices/{invoice_id}", data={
            "client_name": "MCP Integration Client",
            "client_email": "billing@example.test",
            "due_date": "not-a-date",
            "items": "Design | 2 | 75",
            "notes": "",
            "csrf_token": self.csrf_token,
        })
        self.assertEqual(invalid_form.status_code, 400)
        self.assertIn("YYYY-MM-DD", invalid_form.text)
        invalid_amount = self.client.post(f"/app/invoices/{invoice_id}", data={
            "client_name": "MCP Integration Client",
            "client_email": "billing@example.test",
            "due_date": due_date,
            "items": "Design | 2 | -1",
            "notes": "",
            "csrf_token": self.csrf_token,
        })
        self.assertEqual(invalid_amount.status_code, 400)
        self.assertIn("price must be zero or greater", invalid_amount.text)

        saved = self.client.post(f"/app/invoices/{invoice_id}", data={
            "client_name": "Web Edited Client",
            "client_email": "billing@example.test",
            "due_date": due_date,
            "items": "Design | 3 | 50",
            "notes": "Edited from the dashboard",
            "csrf_token": self.csrf_token,
        }, follow_redirects=False)
        self.assertEqual(saved.status_code, 303)
        persisted = paychase.q(
            "SELECT client_name,items,notes FROM invoices WHERE id=?", (invoice_id,), one=True
        )
        self.assertEqual(persisted["client_name"], "Web Edited Client")
        self.assertEqual(json.loads(persisted["items"])[0]["qty"], 3)
        self.assertEqual(persisted["notes"], "Edited from the dashboard")

        updated = self.call_tool(5, "update_invoice", {
            "invoice_id": invoice_id,
            "client_name": "Updated MCP Client",
            "notes": "Updated through MCP",
        })
        self.assertIn("Updated.", updated["content"][0]["text"])
        listed = self.call_tool(6, "list_invoices", {"status": "draft"})
        self.assertIn("Updated MCP Client", listed["content"][0]["text"])
        dashboard = self.client.get("/app").text
        self.assertIn("Updated MCP Client", dashboard)
        self.assertIn(".table-wrap{overflow-x:auto}", dashboard)
        self.assertIn("@media(max-width:600px)", dashboard)

        with patch.object(paychase, "send_email") as send_email:
            sent = self.call_tool(7, "send_invoice", {"invoice_id": invoice_id})
        self.assertIn("Sent to billing@example.test", sent["content"][0]["text"])
        send_email.assert_called_once()
        public_id = paychase.q(
            "SELECT public_id FROM invoices WHERE id=?", (invoice_id,), one=True
        )["public_id"]
        self.assertEqual(self.client.get(f"/i/{public_id}").status_code, 200)

        paid = self.call_tool(8, "mark_paid", {"invoice_id": invoice_id})
        self.assertIn("Reminders stopped", paid["content"][0]["text"])
        persisted = paychase.q(
            "SELECT status,notes FROM invoices WHERE id=?", (invoice_id,), one=True
        )
        self.assertEqual(persisted["status"], "paid")
        self.assertEqual(persisted["notes"], "Updated through MCP")

        self.assertEqual(self.client.get("/cron/run?key=x-unset").status_code, 403)
        original_cron_key = paychase.CRON_KEY
        try:
            paychase.CRON_KEY = secrets.token_urlsafe(32)
            cron = self.client.get(f"/cron/run?key={paychase.CRON_KEY}")
            self.assertEqual(cron.status_code, 200, cron.text)
        finally:
            paychase.CRON_KEY = original_cron_key
        self.assertEqual(
            self.client.get("/logout", follow_redirects=False).status_code, 303
        )
        self.assertEqual(self.client.get("/app", follow_redirects=False).status_code, 303)

    def test_legacy_database_tokens_and_passwords_are_migrated(self):
        legacy_path = os.path.join(_test_directory.name, "legacy.db")
        legacy_token = secrets.token_urlsafe(32)
        password = secrets.token_urlsafe(20)
        old_hash = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), b"paychase-salt", 120_000
        ).hex()
        conn = sqlite3.connect(legacy_path)
        conn.execute(
            "CREATE TABLE users(id INTEGER PRIMARY KEY,email TEXT UNIQUE,pw TEXT,token TEXT UNIQUE)"
        )
        conn.execute(
            "CREATE TABLE invoices(id INTEGER PRIMARY KEY,user_id INTEGER,public_id TEXT UNIQUE,"
            "client_name TEXT,client_email TEXT,items TEXT,currency TEXT,due_date TEXT,notes TEXT,"
            "status TEXT DEFAULT 'draft',created_at TEXT,sent_at TEXT,paid_at TEXT,"
            "reminders_sent INTEGER DEFAULT 0)"
        )
        conn.execute(
            "INSERT INTO users(email,pw,token) VALUES(?,?,?)",
            ("legacy@example.test", old_hash, legacy_token),
        )
        conn.commit()
        conn.close()

        original_path = paychase.DB_PATH
        try:
            paychase.DB_PATH = legacy_path
            paychase.init_db()
            migrated = paychase.q(
                "SELECT pw,token,token_hash FROM users WHERE email=?",
                ("legacy@example.test",),
                one=True,
            )
        finally:
            paychase.DB_PATH = original_path

        self.assertIsNone(migrated["token"])
        self.assertEqual(migrated["token_hash"], paychase.hash_token(legacy_token))
        self.assertEqual(paychase.verify_pw(password, migrated["pw"]), (True, True))


if __name__ == "__main__":
    unittest.main()

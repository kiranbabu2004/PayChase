# PayChase

PayChase hosts invoices, sends them to clients, tracks payment, and schedules reminders. Claude can operate on invoices through the included authenticated MCP server. The application does not call an AI API.

## Local development

1. Create and activate a virtual environment, then install dependencies:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   ```

2. Copy `.env.example` to `.env`. Set `DEMO_EMAIL` and a private `DEMO_PASSWORD` (at least 12 characters recommended), and set a random `SECRET_KEY`. `python-dotenv` loads this file locally.
3. Leave `DATABASE_URL` empty to use SQLite, or provide a PostgreSQL connection URL. The SQLite database defaults to `paychase.db`.
4. Start the production ASGI entry point:

   ```powershell
   uvicorn app:app --reload
   ```

Open <http://localhost:8000>. Database tables are initialized on startup. A login account is created only when both `DEMO_EMAIL` and `DEMO_PASSWORD` are set.

Without `RESEND_API_KEY`, local invoice sending is simulated and does not send email. In production, sending fails explicitly until Resend is configured.

## Database and migrations

Set `DATABASE_URL` to use PostgreSQL; otherwise the app uses SQLite at `DB_PATH`. Tables and the invoice lookup index are initialized on startup. Existing SQLite databases are supported: legacy plaintext MCP tokens are converted to hashes, and legacy password hashes are upgraded after the next successful login. Rotating an MCP token requires updating the Claude connector.

The app does not currently use a versioned migration framework. Back up the database before deploying schema changes.

## Render deployment

The included `render.yaml` configures a Python web service and PostgreSQL database on Render's free plans, health checks, generated `SECRET_KEY`, `CRON_KEY`, and demo password, and the correct `app:app` start command. This keeps the deployment at $0, but it is suitable only for a demo: the web service sleeps after 15 minutes without traffic, and free Postgres is limited to 1 GB, expires after 30 days, has no backups, and is deleted after a further 14-day grace period unless upgraded. Render can suspend free services if monthly usage limits are exceeded. No paid resources are configured.

Set or confirm the Render environment variables:

- Required: `ENVIRONMENT=production`, `DATABASE_URL`, `SECRET_KEY`, `CRON_KEY`, `DEMO_EMAIL`, and `DEMO_PASSWORD`.
- For public invoice links, `BASE_URL` can be omitted on Render; the app uses `RENDER_EXTERNAL_URL`.
- Required to deliver email: `RESEND_API_KEY`. `FROM_EMAIL` selects the sender.
- Optional: `UPI_ID` adds a UPI payment link to public INR invoices.

`/health` checks database connectivity. Call `/cron/run?key=<CRON_KEY>` from an external scheduler to run reminders if the web service may sleep; do not publish the cron key. The server disables request access logs so query-string credentials are not written to application logs.

## Connect Claude through MCP

1. Log in to PayChase and choose **Generate MCP connection token** on the dashboard.
2. Copy the displayed URL immediately; it is shown once, and generating another token invalidates it.
3. In Claude, add a custom connector using that HTTPS URL. The endpoint is `/mcp`; MCP requests require the token. Treat the URL as a password.

MCP tools: `create_invoice`, `list_invoices`, `update_invoice`, `send_invoice`, and `mark_paid`. MCP-created invoices are scoped to the token's user and appear in that user's dashboard.

## Tests

Run the integration tests with `python -m unittest discover -s tests`. They use a temporary SQLite database and stub email delivery; no external email is sent.

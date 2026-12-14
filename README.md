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

PayChase exposes a remote MCP server at `https://paychase-gctg.onrender.com/mcp`. It uses MCP Streamable HTTP over HTTPS; the server does not call an AI API. Claude must be able to reach the endpoint over the public internet.

### Create a connection credential

1. Sign in to PayChase at <https://paychase-gctg.onrender.com/login>.
2. On the invoice dashboard, click **Generate MCP connection token**.
3. Copy the one-time URL immediately. It contains the token and is not shown again. Generating another token invalidates the previous one.
4. Treat the URL and token like a password. Do not paste either into chat, screenshots, source code, or a public issue.

### Add the connector in Claude

For an individual Claude account, open **Customize > Connectors > Add custom connector**. For Team or Enterprise, an authorized owner may first need to add a **Custom > Web** connector under **Organization settings > Connectors**. Claude's interface and permissions can vary by plan; see [Anthropic's remote MCP connector instructions](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

Use either of these authentication setups:

- **API key / Bearer (recommended):** Set the server URL to `https://paychase-gctg.onrender.com/mcp`. Choose **API key** as the sign-in method, paste only the token value from the generated URL (the text after `token=`), and choose **Authorization: Bearer**. Claude adds the `Bearer` prefix.
- **Token URL:** Paste the complete one-time URL from PayChase, including `?token=...`, and choose **No sign-in** if Claude asks. Do not remove the token query parameter.

Do not choose OAuth; PayChase does not implement OAuth. Click **Add**, then enable PayChase for a conversation using the **+ > Connectors** menu. If Claude cannot connect, check that the URL is exactly the HTTPS `/mcp` endpoint, that the token has not been replaced by generating a newer one, and that Render's service is awake.

PayChase accepts the token either as the `token` query parameter or as an `Authorization: Bearer` header. The token is stored as a hash by the application.

### Test the invoice workflow in Claude

Use test data only. Replace `<invoice_id>` with the numeric ID returned by `create_invoice`. The prompts below are separate; review each tool result and the dashboard before proceeding.

1. **Create a draft invoice**

   > Create a test draft invoice for client "PayChase MCP QA" at `qa-recipient@example.test`. Add one line item: "QA service", quantity 1, price 12.34 USD. Use a future due date in YYYY-MM-DD format and note "Automated MCP test only; no payment requested." Do not send it. Return the invoice ID and dashboard edit link.

2. **List invoices**

   > Use PayChase to list all my invoices. Do not create or change anything. Show the test invoice and its status.

3. **Update the test invoice**

   > Update PayChase invoice `<invoice_id>` by changing its notes to "Updated through the Claude MCP test." Do not send it. Confirm the saved values.

4. **Safely check `send_invoice`**

   > Only run this check after confirming `RESEND_API_KEY` is unset in Render. For the PayChase test invoice `<invoice_id>`, call `send_invoice` and confirm it returns "Email delivery is not configured." Do not send any real email. If you cannot confirm that email delivery is disabled, do not call the tool.

   `send_invoice` sends an actual email when `RESEND_API_KEY` is configured. Never use a real customer's invoice for this check.

5. **Mark the test invoice paid**

   > Mark PayChase test invoice `<invoice_id>` as paid for workflow testing only. This changes the invoice status; do not make or imply an external payment. Confirm the result.

6. **Verify the final state**

   > List my paid PayChase invoices and confirm invoice `<invoice_id>` is present with the updated notes. Do not make any changes.

The five tools are `create_invoice`, `list_invoices`, `update_invoice`, `send_invoice`, and `mark_paid`. Invoices created through the authenticated MCP token belong to that token's user and appear in that user's PayChase dashboard. PayChase does not currently provide an invoice-delete tool.

## Tests

Run the integration tests with `python -m unittest discover -s tests`. They use a temporary SQLite database and stub email delivery; no external email is sent.

# Deploy SpeakWell 3.1 with Neon PostgreSQL and Render

This ZIP is prepared for a small, invite-only HTTPS demonstration. It does not contain database credentials, provider credentials, or a pre-existing deployed URL. You must set up the two cloud accounts and test actual access.

## Architecture

```
User browser (HTTPS / WSS)
          |
Render web service (FastAPI + existing frontend)
          |                         |
Neon PostgreSQL                 Gemini + Gnani
users, sessions, history,       AI conversation, STT, TTS
auth revocation, rate limits
```

The application uses PostgreSQL/Neon in production and refuses to fall back to SQLite there. The runtime uses a bounded psycopg connection pool of up to six connections, configured with the Neon pooled URL. Schema initialization uses the direct connection, with TLS, a PostgreSQL transaction-level advisory lock, and idempotent table/index creation. Startup verifies the database and retries temporary connection failures. No new Render database or disk is required. All durable app data remains in Neon, while the existing immediate SSE notifications run in process and periodic refresh retrieves cross-worker changes.

## Step 1 — Create Neon database

1. Open [Neon Console](https://console.neon.tech/) and sign in.
2. Create a project named `speakwell` (or select an existing project/branch reserved for SpeakWell). For the supplied Render configuration choose an available Singapore region when practical, to keep the application and database close together.
3. Select a database, e.g. `neondb`, and a role with permission to create tables and indexes.
4. In the project dashboard, open **Connect**. Select the same branch, database and role.
5. With connection pooling enabled, copy the connection string as your **DATABASE_URL**. The pooled host includes `-pooler`.
6. Disable pooling in the same connection dialog and copy the direct connection string as your **DATABASE_DIRECT_URL**. It must refer to the same endpoint/branch and database. Copy it from Neon; do not try to guess credentials.
7. Keep both strings private. Neon typically supplies the TLS settings `sslmode=require&channel_binding=require`. This app enforces protected TLS for Neon and rejects insecure settings. No database API key is needed.

Example placeholders only (never paste real passwords into chat or GitHub):

```dotenv
DATABASE_URL=postgresql://ROLE:PASSWORD@ep-example-pooler.REGION.aws.neon.tech/neondb?sslmode=require&channel_binding=require
DATABASE_DIRECT_URL=postgresql://ROLE:PASSWORD@ep-example.REGION.aws.neon.tech/neondb?sslmode=require&channel_binding=require
```

If you already have a local SpeakWell 3.x database, the optional migration section below can transfer its owned accounts and sessions. A new project needs no data import.

## Step 2 — Verify locally from Windows + VS Code

Extract the project, open the folder containing this file, and run in PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Paste the newly generated secret in `.env` as AUTH_SECRET and enter the two Neon URLs plus your Gnani and Gemini keys. Keep `APP_ENV=development` and `COOKIE_SECURE=false` for localhost HTTP. Use a separate test branch/database to avoid development writes in production. With only Neon and no AI keys, guided text practice still works; do not enter placeholders as real keys.

Check actual connectivity:

```powershell
python -m app.check_deployment --check-db
python -m app.server
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The first startup initializes the database, so manual SQL creation is not needed. Register a test account, complete an exercise, save it, then restart the app and confirm the saved history persists. In Neon's Tables or SQL Editor, verify table existence and counts, not password hashes or transcript contents.

```sql
SELECT COUNT(*) FROM users;
SELECT COUNT(*) FROM sessions;
SELECT version, applied_at FROM schema_migrations;
```

The app also creates `auth_sessions` and `usage_limits`. To validate a connection without schema changes run only the `--check-db` command. To create the schema without starting the server, use `python -m app.check_deployment --initialize`.

## Step 3 — Upload the code to your Git repository

Create a new private repository if you want to preserve the original. In the extracted project's folder:

```powershell
git init
git add .
git status
git commit -m "Prepare SpeakWell for Neon and Render"
git branch -M main
git remote add origin https://github.com/YOUR-USERNAME/YOUR-REPOSITORY.git
git push -u origin main
```

Replace the example URL with your actual repository URL. Verify `.env`, `.auth-key`, database backups and keys are not staged. The included `.gitignore` excludes secrets and local SQLite. The repository should contain `render.yaml` and `Dockerfile` at its root. The GitHub Actions workflow runs the automated tests, including a disposable PostgreSQL service, and attempts a Docker smoke build. Check it before deploying.

## Step 4 — Create Render service from the Blueprint

1. Open [Render Dashboard](https://dashboard.render.com/).
2. Choose **New → Blueprint**, connect the GitHub repository from Step 3, and select its main branch. The blueprint path is `render.yaml`.
3. Review the resources. The supplied file creates **one Docker web service in Singapore on the Free demo plan**, no Render database. Confirm your chosen plan and budget. Change plan before deployment if you require always-on service.
4. When prompted, personally enter these four private values in the dashboard:

| Variable | Value |
| --- | --- |
| DATABASE_URL | Neon pooled connection URL |
| DATABASE_DIRECT_URL | Neon direct connection URL, same branch/database |
| GNANI_API_KEY | Active Gnani API key ID |
| GEMINI_API_KEY | Active Gemini API key |

Render generates AUTH_SECRET and REGISTRATION_CODE and sets APP_ENV=production, HOST=0.0.0.0, PORT=10000, COOKIE_SECURE=true and ALLOW_PUBLIC_SIGNUP=false. The default signup method is invite-only. Review the values in Render's Environment tab. Share the generated **registration code** only with intended testers. To open signup deliberately, remove REGISTRATION_CODE, set ALLOW_PUBLIC_SIGNUP=true, and redeploy; review quota limits and add additional abuse prevention first.

5. Deploy the Blueprint. Watch the service logs until the web service starts and health check passes. The web service forwards WebSockets and uses the platform HTTPS hostname; the browser connects via WSS automatically.
6. Copy your actual Render public URL from its dashboard. It is not generated or known in advance. Open the site and verify the checklist below. For a custom domain, add it to ALLOWED_HOSTS; the default Render hostname is allowed automatically.

**Manual alternative:** Create a Web Service from the repository, select Docker runtime and the root Dockerfile, set the same variables manually (generate a random AUTH_SECRET and REGISTRATION_CODE yourself), set health check to /api/health. The Dockerfile starts the app; you do not need to provide a separate build or start command.

### Pricing and cold starts

The provided Blueprint selects the free web-service plan for a portfolio demo, not guaranteed production uptime. Render may stop an idle free service after 15 minutes and restart it on new traffic. A paid plan avoids that idle suspension. Neon is a separate hosted service; check your Neon plan's quota, compute and storage usage and any charges. The HTTP health checks and active users can keep database compute awake. Gnani and Google may have separate usage/billing limits. Set alerts and spending limits with each provider before exposing the app. Do not add a payment method or choose a paid plan until you have reviewed the costs.

References (official docs):
- Neon connection options: https://neon.com/docs/connect/connect-securely
- Neon pooled/direct connections: https://neon.com/docs/connect/connection-pooling
- Render blueprint reference: https://render.com/docs/blueprint-spec
- Render HTTPS health checks: https://render.com/docs/health-checks
- Render WebSockets: https://render.com/docs/websocket
- Render free plan limits: https://render.com/docs/free

## Optional — migrate existing SpeakWell 3.x SQLite accounts/history

Skip this for a new project. Before importing: back up the SQLite file, stop any running local app, ensure your Neon target is an empty dedicated database, and set your Neon URLs privately in .env. Prefer importing into an isolated test branch first.

```powershell
python -m app.migrate_sqlite --source "C:\path\to\backed-up\data.sqlite3"
```

This default dry run reads only the source, prints counts and makes no database changes. If you confirm the target is empty and the counts correct:

```powershell
python -m app.migrate_sqlite --source "C:\path\to\backed-up\data.sqlite3" --apply
```

The import initializes required schemas, refuses a nonempty target, and transfers users and only their owned sessions in a single transaction. Password hashes are preserved so users can log in again. Old anonymous/orphan records, login tokens, and usage counters are not copied. No records are assigned to a new account. Stop and inspect the target if the outcome is uncertain. Do not store your SQLite backup in the repository.

## Step 5 — Release checklist

- [ ] Run the full dependency installation, automated CI, and actual PostgreSQL/direct/pooled check.
- [ ] Confirm `https://YOUR-ACTUAL-HOST/api/health` returns HTTP 200 with database ready.
- [ ] Register with the invitation code; log out and in again and check browser Secure/HttpOnly cookie.
- [ ] Use a second account; ensure neither account can see the other's sessions.
- [ ] Complete a guided practice; verify the Neon counts increase.
- [ ] Redeploy or restart the web service; saved user data should remain in Neon.
- [ ] Enable consent; test microphone permission, Gnani live recognition and voice playback against your live key.
- [ ] Test Gemini chat and text review against your live model/quota.
- [ ] Test quota error messages, account deletion on a disposable account, session export, and mobile browser.
- [ ] Review privacy/retention, backups, rate limits, provider charges, monitoring, and access restrictions. Limit initial access to trusted testers. Email verification, password recovery, MFA, formal security review, and a full load/accessibility audit are still future work.
- [ ] If inviting larger public traffic, upgrade the hosting plan as appropriate and add distributed connection limits and stronger abuse mitigation.

## Common errors

| Error | What to check |
| --- | --- |
| Database URL missing | Add DATABASE_URL and DATABASE_DIRECT_URL to Render private environment settings. |
| Neon endpoint mismatch | Ensure pooled and direct URLs are copied for the *same branch/database/endpoint*. |
| SSL/authentication error | Recopy the current connection string, check password and TLS parameters, use the full psycopg binary dependencies. |
| psycopg unavailable | Install requirements.txt or requirements-postgres.txt. |
| Database unavailable / health 503 | Check Neon project status, network reachability, credentials and quota. A cold database can delay initial startup. |
| Unable to register | Check REGISTRATION_CODE in Render's Environment tab; default deployment is invite-only. |
| AI/provider unavailable | Check server-side keys, consent, selected model access and quota. |
| Microphone unavailable | Use the deployed HTTPS URL, enable browser permission, test a supported browser. |
| App sleeping | Free demo hosting has cold starts; wait for the health check and refresh. |

Neither live Neon connectivity nor a live Render deployment was attempted with real accounts or secrets in the development workspace. Follow the checklist before treating this as a public production release.

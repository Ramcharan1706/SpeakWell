# SpeakWell 3.1 — Neon edition — AI speech & language practice studio

SpeakWell combines guided speech exercises, live Gnani speech recognition, contextual Gemini conversation, and Gnani voice playback. This upgrade keeps the original FastAPI and vanilla JavaScript application and introduces personal accounts, private sessions, language coaching and a richer progress dashboard.

**Practice aid only.** Text overlap and Gemini text suggestions are not pronunciation, fluency, articulation, diagnosis or clinical assessments. Guided practice remains usable without provider keys. Voice and AI features require access to the actual providers and learner consent.

## Deploy with Neon and Render

Follow [DEPLOYMENT.md](DEPLOYMENT.md) for the current cloud-specific setup, Neon connection check, optional SQLite import, Render Blueprint, and release checklist. The cloud build defaults to invite-only signup and requires PostgreSQL; it never falls back to SQLite. The previous sections of this README describe general application usage.

## Forgotten passwords

The app owner can set a new password with `python -m app.reset_password user@example.com`, using the same database settings as the app.

## What's new

- Registration, login and logout; salted PBKDF2 password hashing; signed, expiring JWT in an HttpOnly same-site cookie; server-side session revocation and CSRF protection.
- Account-scoped history, private live-sync notifications, session deletion, password-confirmed account deletion and spreadsheet-safe CSV export.
- SQLite for development; Neon/PostgreSQL for deployment, using a TLS-protected runtime pool and a direct schema connection.
- Database-backed sign-in, write, speech and model request rate limits; daily user usage display and a global provider request cap.
- Text-only grammar and vocabulary suggestions powered by Gemini, with no fabricated AI results when the provider is unavailable.
- Interview role-play and learner-defined custom conversation topics. The original four exercises and six scripted scenarios remain.
- Personal language and daily goal preferences; seven-day activity chart, streak, practice recommendations and saved transcripts.
- Provider consent settings: optional and changeable. Turning consent off blocks new provider requests.
- Normalized text matching, including punctuation handling.
- Request-size limit, WebSocket audio/frame/time bounds, health endpoint, provider request logging, Dockerfile and CI workflow.

## Run locally (Windows)

1. Extract the ZIP. Open its project folder (the folder containing this README) in VS Code.
2. Open a PowerShell terminal. We recommend Python 3.12.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

If PowerShell blocks script activation, use Command Prompt instead:

```bat
.venv\Scripts\activate.bat
python -m pip install -r requirements.txt
copy .env.example .env
```

3. Open `.env` and add your valid Gnani API Key ID and Gemini API key. Leave them blank if you only want local guided text practice, accounts and history.

```dotenv
GNANI_API_KEY=YOUR_NEW_GNANI_KEY
GEMINI_API_KEY=YOUR_GEMINI_KEY
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_FALLBACK_MODEL=
HOST=127.0.0.1
PORT=8000
DATABASE_PATH=./data.sqlite3
COOKIE_SECURE=false
APP_ENV=development
```

Model availability depends on your provider account. Set an optional fallback only to a model verified in your account. Never commit your `.env` or share credentials. If the Gnani package cannot be installed, use `python -m pip install -r requirements-core.txt` for **text-only** operation, and leave the Gnani key blank. PostgreSQL-only text installations can use `requirements-postgres.txt`. The full package adds the Gnani SDK and the PostgreSQL driver.

4. Start the backend:

```powershell
python -m app.server
```

5. Open **http://127.0.0.1:8000**. Choose **Create an account**, enter a name, email and a password of at least 12 characters. Optional provider consent enables AI/voice features when keys are configured. You can change it in Account.
6. Choose an exercise, type your transcript, and click Review practice. Visit Progress to see the session. With valid keys and consent, start an AI conversation or review text in the Language coach. If only Gemini is configured, text chat and coaching work without speech playback.
7. Account lets you edit your daily goal and language, monitor today's provider request count, sign out, or permanently delete the account. Export and delete individual sessions from Progress.

For macOS/Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -m app.server
```

## Database setup

SQLite is recommended for local testing. The app creates its tables on startup and makes its private local signing key in `.auth-key` if no AUTH_SECRET is configured. Back up your SQLite file and protect it and the signing key. Older anonymous rows are preserved but quarantined (their user_id remains NULL); they are never assigned automatically to the first newly registered user. Do not expose legacy records without a verified owner.

For PostgreSQL, install the PostgreSQL driver and create a database/user using pgAdmin or your database host, with permission to create tables and indexes in the chosen database. For example, create a database called `speakwell`.

Set these in `.env`, substituting real credentials (URL-encode password characters as needed):

```dotenv
DATABASE_URL=postgresql://speakwell_user:YOUR_PASSWORD@localhost:5432/speakwell
# For Neon, also set DATABASE_DIRECT_URL to the same branch's direct URL.
AUTH_SECRET=YOUR_LONG_RANDOM_SIGNING_SECRET
```

Generate a persistent secret with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Restart the server. `DATABASE_URL` overrides SQLite. Tables and indexes are created on startup; data is not copied from SQLite automatically. Never direct tests at a production database. PostgreSQL integration is included but could not be run locally in the upgrade environment; the CI workflow provides a disposable PostgreSQL test database.

## Deployment preparation

Do not publish a public service before completing the release checklist in DEPLOYMENT.md. The included Dockerfile packages the server and the GitHub Actions workflow tests Python, JavaScript and the PostgreSQL integration. Neither a cloud account nor live services have been deployed.

For an HTTPS web service host with a persistent PostgreSQL database:

| Setting | Value |
| --- | --- |
| Runtime | Python 3.12 |
| Build command | `pip install -r requirements.txt` |
| Start command | `python -m app.server` |
| Health check | `/api/health` |
| Listen host | `HOST=0.0.0.0` |
| Listening port | Host's injected `PORT` |
| Credentials | Host's private environment-variable settings |

Set `APP_ENV=production`, `COOKIE_SECURE=true`, a persistent random `AUTH_SECRET`, `DATABASE_URL`, the direct migration URL where needed, and `REGISTRATION_CODE` for invitation-only registration in addition to the server-only provider keys. See DEPLOYMENT.md for the automatic Render Blueprint. Serve through HTTPS; the browser microphone needs a secure context (localhost is suitable for local testing). Use a proxy with request and connection limits, correct Host forwarding and WebSocket/SSE support; do not trust arbitrary forwarded IP headers. Configure backups and monitor provider quota/cost separately. If using SQLite in Docker for a local demo, mount a writable persistent directory at /data (container UID 10001).

Rate limits are fixed-window application caps (12 sign-in attempts per IP per five minutes, 60 authenticated writes/minute, 20 AI/voice HTTP requests/minute, 8 speech connections/minute, 120 shared provider requests per user/day and 1,000 provider requests globally/day). A request attempt can consume quota even if it fails. They are not a billing estimate, concurrency guarantee, DDoS defense or replacement for provider budget alerts. Daily counts and streaks use UTC.

Provider audio is streamed to Gnani; user transcript/context is sent to Gemini; AI reply text is sent to Gnani for playback. The application saves transcripts only on explicit save, not microphone recordings; provider retention is separate. The opt-in acknowledgements and deletion controls are practical prototype features, not a legal compliance certification.

Sessions have an eight-hour lifetime. SSE notifications are still process-local for immediate updates, with ten-second authenticated periodic refresh events that let the UI sync across instances. An external broker such as Redis and distributed connection limits are recommended for larger-scale deployment. Export files contain personal transcript data and should be stored privately.

## API and code map

| Component | File |
| --- | --- |
| API, auth, rate limits, history, progress, WebSocket and SSE | `app/server.py` |
| Password hashing and JWT signing | `app/security.py` |
| SQLite/PostgreSQL connection | `app/storage.py` |
| Exercises and voice/AI provider clients | `app/services.py` |
| Existing web interface plus account and coaching features | `app/static/index.html`, `app/static/app.js`, `app/static/styles.css` |
| Automated tests | `tests/` |

- Public GET: health, exercises, scripted conversations. Public POST: register, login.
- Private: profile, logout, account deletion, progress, usage, personal sessions and CSV export.
- Provider-gated POST: Gemini reply/stream/review; Gnani speak. WebSocket: /ws/prisma.
- Practice POST: /api/practice/feedback, /api/conversations/complete, /api/gemini/save.
- Live refresh: /api/events. All authenticated mutations require the CSRF value returned by registration, login or /api/me in the X-CSRF-Token header.

## Automated testing

```powershell
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
python -m compileall -q app tests
node --check app/static/app.js
```

To test PostgreSQL locally, set TEST_DATABASE_URL to a **disposable test database** and install the full requirements. No provider keys are needed for mocked tests. Live provider requests, actual microphone playback and cross-browser testing require separate manual validation. ### Validation status (2026-12-22)

The previous local upgrade run discovered **88 tests: 80 passed, 8 skipped, no failures**. The skipped tests require the Gnani SDK or a dedicated PostgreSQL database. Python and JavaScript syntax, HTML element ID consistency, configuration checks and SQLite smoke tests passed. PostgreSQL driver behavior was mocked; live Neon connectivity, Docker/Render deployment, real provider calls and browser/microphone flows remain unverified. Follow the deployment checklist before making the application public.

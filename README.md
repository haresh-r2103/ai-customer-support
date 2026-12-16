# AI customer support

A support inbox assistant for Gmail, built in Python. It watches a mailbox, answers customers
from a knowledge base using Claude, and hands difficult emails to a person. Every conversation
is recorded in Postgres.

**Status: work in progress.** The full email flow is connected. It has been tested offline with
scripted AI answers and with a few real AI calls, but not yet with a larger set of questions or a
live mailbox.

## What it does

1. Polls Gmail for new mail, and skips newsletters, auto-replies and its own messages.
2. Classifies each email with a small, cheap model.
3. Drafts a reply with a larger model that looks up facts in the knowledge base.
4. Checks the draft in plain Python, then sends it in the same thread. If a check fails, or the
   customer needs a person, it sends a short acknowledgement and adds the Gmail label
   `needs-human`.
5. Saves the ticket, the messages and the decision to Postgres.

Failed emails are retried without replying twice. A small admin dashboard shows events and
tickets and lets you edit the knowledge base.

## Requirements

- Python 3.13 and [uv](https://docs.astral.sh/uv/)
- A Gmail account to use as the support mailbox
- A Google Cloud project with the Gmail API enabled
- A [Supabase](https://supabase.com) project and the Supabase CLI
- An [Anthropic API key](https://console.anthropic.com). API calls are paid.

## Setup

**1. Install dependencies and create your settings file**

```sh
git clone https://github.com/haresh-r2103/ai-customer-support.git
cd ai-customer-support
uv sync
cp .env.example .env
```

**2. Connect Gmail**

In Google Cloud, create an OAuth client of type *Desktop app*. Download it as
`credentials.json` into the project root, then run:

```sh
uv run python scripts/get_refresh_token.py
```

Sign in with the support mailbox. Copy the three `GOOGLE_...` lines it prints into `.env`.

**3. Create the database tables**

```sh
supabase login
supabase link --project-ref <your-project-ref>
supabase db push --remote --dry-run   # preview
supabase db push --remote             # apply
```

Copy the Postgres connection string from the Supabase dashboard into `DATABASE_URL`.

**4. Check `.env`**

| Variable | Needed now? | Purpose |
|---|---|---|
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REFRESH_TOKEN` | Yes | Gmail access |
| `DATABASE_URL` | Yes | Postgres connection |
| `ANTHROPIC_API_KEY` | Yes | Access to the AI models |
| `CLASSIFIER_MODEL`, `AGENT_MODEL` | Optional | Which models to use. The defaults are Claude Haiku 5.5 and Sonnet 5.5 |
| `POLL_INTERVAL_SECONDS` | Optional | Seconds between inbox checks |
| `RUN_POLLER` | Only on Render | `true` runs the poller inside the web app. Leave it `false` locally |
| `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD` | For the dashboard | Dashboard login. Use a long random password; while it is empty, every login is refused |

Never commit `.env` or `credentials.json`. Both are in `.gitignore`.

**5. Load the knowledge base**

The files in `knowledge_base/` hold the facts the AI may use. Edit them for your own store, then
copy them into the database:

```sh
uv run python -m scripts.seed_knowledge
```

Run this again after every edit. It does not delete entries whose heading you renamed or removed.

The sample content is for a store called Harbor & Pine. The store name, the topics and the
product rules are also written into the code in `app/ai/`, so change those too.

## Run

> **This sends real, AI-written email.** On each check, the poller handles up to 10 emails in
> the inbox that it has not handled before, including old ones. No one approves a reply before
> it is sent. Use a test mailbox first.
>
> Customer emails are sent to the Anthropic API and stored in your database.

```sh
uv run python -m app.poller
```

Handled emails get the Gmail label `ai-processed`. While any message in a thread has
`needs-human`, the AI does not reply in that thread. Remove the label from every message to hand
the thread back. Stop the poller with `Ctrl+C`.

The web API is a separate process and is not needed for email. It has a health check, and
serves the admin dashboard:

```sh
uv run uvicorn app.main:app --reload
curl http://127.0.0.1:8000/health
```

### Dashboard

Needs Node.js 22. Set `DASHBOARD_PASSWORD` in `.env`, then restart the API: it reads `.env`
only when it starts.

To work on it, run three terminals:

```sh
uv run fastapi dev app/main.py                        # API on 127.0.0.1:8000
uv run watchfiles "python -m app.poller" app .env     # poller, restarts on changes
cd dashboard && npm install && npm run dev            # dashboard on http://localhost:5173
```

To serve the built dashboard from FastAPI instead, run `cd dashboard && npm run build`, then
open http://127.0.0.1:8000 with the API running.

The **Check inbox now** button runs a poll right away, so it also sends real email. Edits saved
on the **Knowledge base** tab are used from the next email on. They change only the database:
running `scripts.seed_knowledge` afterwards overwrites them with the Markdown files.

## Deploy to Render (free)

One free Render web service serves the dashboard and runs the poller. Supabase stays as it is.
See [ARCHITECTURE.md](ARCHITECTURE.md#deployment) for how it fits together.

**Before you start**

- Apply the database migrations: `supabase db push --remote`.
- In Google Cloud, set the OAuth consent screen to **In production**. In **Testing**, the
  Gmail refresh token expires after 7 days and the poller stops.
- Stop any poller running on your laptop. Two pollers would answer the same inbox.
- Use Supabase's **Session pooler** string as `DATABASE_URL` (Connect → Session pooler). The
  direct connection is IPv6 only, and Render cannot reach it.

**Create the service**

1. Push this repo to GitHub.
2. In Render, choose **New → Blueprint**, connect the repo and pick the branch to deploy.
   Render reads `render.yaml`.
3. Fill in the secrets it asks for: `DASHBOARD_PASSWORD` (long and random: the dashboard is on
   the public internet), `DATABASE_URL`, `ANTHROPIC_API_KEY`, `GOOGLE_CLIENT_ID`,
   `GOOGLE_CLIENT_SECRET` and `GOOGLE_REFRESH_TOKEN`.
4. Wait for the first deploy, then open `https://<service>.onrender.com/health`.

**Keep it awake**

A free service sleeps after 15 minutes without requests, and then nothing polls the inbox. At
[cron-job.org](https://cron-job.org) (free), create a job that requests
`https://<service>.onrender.com/health` every 10 minutes.

**Check it**

- Render's **Logs** tab shows `Started the poller inside the web app`, then a line per poll.
- Send a test email and watch it on the dashboard's **Events** tab.

Every push to the deployed branch redeploys. A container restarted mid-email is safe: the
email is taken over after 10 minutes.

## Learn more

- [ARCHITECTURE.md](ARCHITECTURE.md): how the parts fit together, and the data model
- [learning.md](learning.md): what each file and function does

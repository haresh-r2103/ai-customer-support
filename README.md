# AI customer support

A support inbox assistant for Gmail, built in Python. It watches a mailbox, records each
conversation in Postgres, and replies in the same email thread.

**Status: work in progress.** Every eligible email currently gets the same fixed
acknowledgement. No AI model is connected yet.

| Working now | Planned |
|---|---|
| Polls Gmail for new mail | Classify each email |
| Skips newsletters, auto-replies and its own mail | Draft replies from a knowledge base |
| Saves tickets and messages to Postgres | Hand difficult threads to a person |
| Sends an acknowledgement in the same thread | Dashboard |
| Retries failed emails without replying twice | |

## Requirements

- Python 3.13 and [uv](https://docs.astral.sh/uv/)
- A Gmail account to use as the support mailbox
- A Google Cloud project with the Gmail API enabled
- A [Supabase](https://supabase.com) project and the Supabase CLI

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
| `POLL_INTERVAL_SECONDS` | Optional | Seconds between inbox checks |
| `ANTHROPIC_API_KEY`, `CLASSIFIER_MODEL`, `AGENT_MODEL` | Not yet | For the planned AI steps |
| `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD` | Not yet | For the planned dashboard |

Never commit `.env` or `credentials.json`. Both are in `.gitignore`.

## Run

> **This sends real email.** On each check, the poller replies to up to 10 emails in the
> inbox that it has not handled before, including old ones. Use a test mailbox first.

```sh
uv run python -m app.poller
```

Handled emails get the Gmail label `ai-processed`. Stop the poller with `Ctrl+C`.

The web API is a separate process and is not needed for email. It only has a health check:

```sh
uv run uvicorn app.main:app --reload
curl http://127.0.0.1:8000/health
```

## Learn more

- [ARCHITECTURE.md](ARCHITECTURE.md): how the parts fit together, and the data model
- [learning.md](learning.md): what each file and function does

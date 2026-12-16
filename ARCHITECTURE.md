# Architecture

How the parts of this project fit together. For a file-by-file explanation of what each
piece of code does, see [learning.md](learning.md).

Status: the whole email flow is connected. Each eligible email is classified, then answered by
the AI or handed to a colleague. It has been tested offline with scripted AI answers, and
with a few real AI calls that sent no email. A small admin dashboard shows events and tickets and edits the knowledge base.
Planned parts are marked *(planned)* throughout.

## The idea in one paragraph

A support mailbox is polled on a loop. Each new email is pulled from Gmail, checked
against a set of guards that decide whether a robot may answer it at all, and then —
classified and either answered by an LLM in the same Gmail thread or labelled for a human.
Every email keeps a label in Gmail so it is never handled twice, and the outcome is recorded
in Postgres so a dashboard can show what the agent did.

## Processes

Locally, two processes run side by side. They share settings and the mailbox, and nothing else.
On Render they are one: see [Deployment](#deployment).

| Process | Entry point | Job |
|---|---|---|
| Poller | `python -m app.poller` | Watches the inbox and processes mail. This is the product. |
| Web API | `uvicorn app.main:app` | Serves `/health`, the dashboard API under `/api`, and the built dashboard. |

The poller is not started by the web app, and the web app is not needed for mail to be
answered. Keeping them apart means a crashed or restarted web server never drops email.
The one overlap is `POST /api/poll`, the dashboard's "Check inbox now" button: it runs the
poller's `poll_once()` inside the web process. The claim in `db.start_event()` keeps the two
from handling the same email, and FastAPI runs the route in a worker thread, so other requests
are still answered while it waits on the AI.

## Flow of one email

```
                  ┌──────────────────────────┐
                  │   Gmail  (support box)   │
                  └────────────┬─────────────┘
         in:inbox -label:ai-processed        ▲  reply in same thread
                               │             │  + labels
                               ▼             │
┌──────────────────────────────────────────────────────────┐
│  app/poller.py          loop every POLL_INTERVAL_SECONDS │
│                                                          │
│   poll_once()  ──►  list_new_message_ids()               │
│        │                                                 │
│        └─ for each id ─►  handle_message()  ◄────────────┼── app/pipeline.py
└──────────────────────────────────────────────────────────┘
                               │
                               ▼
         ┌─────────────────────────────────────────┐
         │  app/pipeline.py   handle_message()     │
         │                                         │
         │  1. start_event()   claim               │
         │       None → label, return              │
         │  2. get_message()                       │
         │  3. skip_reason()   guards.py           │
         │       reason → 'skipped', no ticket     │
         │  4. upsert_ticket() + save_message in   │
         │  5. retry? find_reply() in Gmail        │
         │       found → skip to 9                 │
         │  6. is_escalated() → 'skipped'          │
         │  7. decide()        app/ai/             │
         │  8. save_decision(), send_reply()       │
         │  9. save_message out                    │
         │ 10. ticket 'answered', or 'escalated'   │
         │       + needs-human label               │
         │ 11. add ai-processed                    │
         │ 12. finish_event()                      │
         │     AI down: release_event(), back off  │
         │     other error: fail_event(), 3 tries, │
         │       then needs-human                  │
         └─────────────────────────────────────────┘
                               │
                               ▼
         ┌─────────────────────────────────────────┐
         │  Postgres  (DATABASE_URL)               │
         │  hosted Supabase · live, via app/db.py  │
         └────────────────────┬────────────────────┘
                              │ read
                              ▼
         ┌─────────────────────────────────────────┐
         │  app/main.py  FastAPI                   │
         │   GET /health          (no login)       │
         │   /api/...  dashboard API, Basic login  │
         │     POST /api/poll → poll_once()        │
         │   /  built React dashboard              │
         └─────────────────────────────────────────┘
```

## Layers

The code is deliberately thin and one-directional. Nothing lower in this list imports
anything above it.

```
  app/poller.py     scheduling: when work happens
        │
        ▼
  app/pipeline.py   decisions: what to do with one email
        │
        ├──── app/guards.py   pure rules: may we reply at all?
        │
        ├────────────────┐
        ▼                ▼
  app/gmail.py      app/db.py      I/O: Gmail, and Postgres
        │                │
        └───────┬────────┘
                ▼
  app/config.py     settings, loaded once from .env
```

- **`config.py`** is a leaf. It reads `.env` through `pydantic-settings` and fails at
  import time if a required variable is missing, so a misconfigured deploy dies at
  startup rather than on the first email.
- **`gmail.py`** knows Gmail and nothing about support. It never decides what to say.
  Besides the `Gmail` client it holds pure helpers — `get_headers`, `get_body`,
  `strip_quoted`, `format_thread` — that turn Gmail's MIME payloads into the plain text
  a model can read.
- **`guards.py`** holds the rules about *whether* to reply, as one pure function over a
  message and its headers. No I/O, so it is the one piece of judgement that can be tested
  with handmade data and no mailbox.
- **`db.py`** is the same idea for Postgres: every query lives there and none of it
  decides anything. Each function is safe to run twice, because the poller retries.
- **`pipeline.py`** is where judgement lives, and the only module that imports both
  `gmail.py` and `db.py` — they never import each other, so Gmail code has no idea the
  database exists. It splits again internally: `handle_message()` does the bookkeeping
  (claim, label, record, retry) and `process()` does the work, so the retry policy is
  written once and does not change as the agent grows.
- **`app/ai/`** holds the model code. `pipeline.py` calls `decide()`, the only entry point. `decide.py` runs `classifier.py`, `agent.py`
  and `rules.py` in order. `rules.py` is the pure one, like `guards.py`: product policy with
  no I/O. The agent also reads `db.py`, through two read-only tools, and never touches Gmail. So the
  model cannot send mail or change data; only the pipeline can.
- **`poller.py`** only answers "when". It owns logging configuration and the retry
  behaviour.

The payoff is that the agent can be built and evaluated against `format_thread` output
without Gmail in the loop, and `gmail_check.py` can exercise Gmail without the agent.

## State: where each fact lives

| Fact | Where it lives | Why there |
|---|---|---|
| Which mail was handled | Gmail label `ai-processed` | Survives restarts and needs no database. Gmail is already the source of truth. |
| Which thread a human owns | Gmail label `needs-human` | Visible to the support team in their own inbox, not only in a dashboard. |
| Conversation history | The Gmail thread | No need to mirror it; `get_thread` + `format_thread` rebuild the model's context on demand. |
| What the agent decided and why | Postgres, via `db.py` — tickets, mail in both directions, skip reasons, and each decision in `events.result` | Needed for the dashboard, metrics and evals — things Gmail cannot answer. See [Data model](#data-model). |
| Support content | `knowledge_base/*.md`, copied to Postgres by the seed script | Reviewed and versioned like code; the table is a copy for the agent to query. |
| Credentials and models | `.env` → `settings` | Never in code; `.env` is git-ignored. |

Labels, not a queue, are the idempotency mechanism. The query
`in:inbox -label:ai-processed` is the work list, and the label is written last in
`handle_message`, so a crash mid-processing leaves the message eligible for the next
poll. The cost of that choice is at-least-once delivery: a crash after sending a reply
but before labelling would send twice.

`start_event()` addresses this, and `pipeline.py` calls it as its first statement. It
claims the message in Postgres *before* any work, so two pollers cannot both take one
email. The Gmail label is no longer the safety mechanism — it is a convenience for people
reading the mailbox, and a way to drop a message out of the work queue once it is
finished or abandoned.

**The claim alone does not make the reply safe.** It stops two workers racing, but not one
worker retrying after a partial success: if the reply goes out and the next database write
fails, the event is marked `failed` and the next poll runs `process()` again from the top.
Every other step repeats harmlessly; sending does not.

So on a retry, `process()` calls `gmail.find_reply()` before sending. It asks Gmail because
Gmail is the only system certain to know whether a send happened; our database may be exactly
what failed.

Finding a reply is not enough, because the ticket also needs to know what was decided. So the
decision is saved to `events.result` *before* sending. A retry that finds a reply reads the
decision back and finishes the saving, without asking the AI again. A reply with no saved
decision was written by a colleague, so the email is skipped.

### What the AI remembers

Nothing, between emails. Each run gets the full Gmail thread as text, so a customer who replies
in the same thread is answered with the whole conversation in view. A new email starts a new
thread and a new ticket, with no link to earlier ones. While a thread has `needs-human`, the AI
stays out of it.

### Known hole

One hole remains:

- A process that dies mid-handling leaves its row at `status = 'processing'`, which no
  code re-claims, and `handle_message()` labels such a message out of the queue on its
  next poll. That email is silently dropped. Closing it needs a lease timeout in
  `start_event()`.

## Data model

Defined in `supabase/migrations/20261213151208_create_tables.sql` and applied to the
hosted Supabase project (`ap-southeast-1`, Postgres 17). `app/db.py`
has queries for all four. Field-by-field notes are in [learning.md](learning.md).

`knowledge_base` is filled separately from the email flow. The source of truth is the
Markdown in `knowledge_base/`; `scripts/seed_knowledge.py` is run by hand to copy it into
the table. The agent in `app/ai/agent.py` reads it back by section through `db.py`.

```
knowledge_base/*.md ──► scripts/seed_knowledge.py ──► knowledge_base table ──► app/ai/agent.py
```

Why it is built this way:

- **A knowledge base at all:** the agent must answer from real policies, not guess.
- **Files as the source, a table as the copy:** Markdown is easy to edit and review in git;
  the table lets the agent query one section at a time.
- **Lookup in two steps:** `list_sections()` gives the topics, then `get_section()` loads
  one. The agent reads only what a question needs, which keeps model calls small.

The cost is that the two can drift: an edited file changes nothing until the script is run
again, and the script never deletes rows for headings that were renamed or removed.

There is no local database. Docker is not installed on the development machine, so
`supabase start` cannot run and the hosted project is used for development too — which
means a migration is applied straight to the real database, with no throwaway copy to
rehearse on. Preview every push with `supabase db push --remote --dry-run` first.

```
┌──────────────────────────┐        ┌──────────────────────────┐
│  events                  │        │  knowledge_base          │
│                          │        │                          │
│  one row per EMAIL the   │        │  one row per policy      │
│  poller picked up        │        │  snippet the agent        │
│                          │        │  answers from            │
│  gmail_message_id  uniq  │        │                          │
│  status  processing →    │        │  unique (section, title) │
│    processed/skipped/    │        │                          │
│    failed                │        │  no link to anything —   │
│  attempts, error         │        │  reference data, read    │
│  result  jsonb           │        │  on every reply          │
│  created_at/processed_at │        └──────────────────────────┘
└───────────┬──────────────┘
            ╎
            ╎ same gmail_message_id,
            ╎ NO foreign key  (see below)
            ╎
┌───────────▼──────────────┐
│  messages                │
│                          │
│  one row per EMAIL in a  │
│  conversation            │
│                          │
│  ticket_id      ─────────┼──────┐  on delete cascade
│  gmail_message_id  uniq  │      │
│  direction  in / out     │      │
│  from_address, body      │      │
└──────────────────────────┘      │
                                  │  N
                                  │
                                  │  1
                       ┌──────────▼───────────────┐
                       │  tickets                 │
                       │                          │
                       │  one row per             │
                       │  CONVERSATION            │
                       │                          │
                       │  gmail_thread_id   uniq  │
                       │  customer_email          │
                       │  subject, category       │
                       │  status  open/answered/  │
                       │    escalated             │
                       │  proposed_action         │
                       └──────────────────────────┘
```

### Grain

The single most important thing about these tables is what one row *means*:

| Table | One row is | Mirrors in Gmail |
|---|---|---|
| `events` | one attempt to handle one email | the `ai-processed` label |
| `tickets` | one customer conversation | a thread, and the `needs-human` label |
| `messages` | one email inside a conversation | a message in that thread |
| `knowledge_base` | one piece of support policy | nothing |

`events` and `messages` therefore look similar — both are per-email — but they answer
different questions. `events` is operational: *did the machine finish, how long did it
take, why did it break.* `messages` is the conversation: *what was actually said.* A
spam email gets an `events` row with `status = 'skipped'` and no ticket or message at
all.

### Why `events` has no foreign key

An `events` row is inserted **before** the email has been read, so at that moment there
is no ticket to point at and no idea whether there ever will be one. Adding
`ticket_id` would mean either a nullable column that is null for every failure, or
delaying the insert until after the work — which is exactly the window the row exists to
protect.

The two are joined on `gmail_message_id` when needed, which both tables keep `unique`.

### The two status columns

`events.status` and `tickets.status` are not redundant; they track different lifecycles.

- `events.status = 'processed'` means *the program did its job* — it reached a decision
  and stopped. It can be `processed` while the customer is still waiting on a human.
- `tickets.status = 'answered'` means *the customer's problem is resolved.*

An escalated ticket is the clear case: `events.status = 'processed'` (the agent
successfully decided to escalate) and `tickets.status = 'escalated'` (nobody has helped
the customer yet).

### What the database adds over Gmail labels

Gmail already holds the threads and the two labels, so the database is not storing it
for lack of anywhere else. It exists for the three things labels cannot do:

1. **Close the double-send gap.** Labelling last means a crash after sending but before
   labelling sends twice. A unique `gmail_message_id` inserted *first* turns the second
   attempt into a unique violation — which is exactly what `db.py`'s `start_event()`
   does, in a single statement, so two pollers cannot both claim one email.
2. **Record failures and reasons.** A label cannot hold a traceback, an attempt count, a
   category, or why the agent escalated.
3. **Answer questions over time.** How many tickets a day, what share escalate, median
   handling time — queries Gmail cannot run, and what the dashboard and evals need.

## Failure handling

Two nested `try/except` layers in `poller.py`:

- inner, per message — one malformed email is logged with a traceback and skipped; the
  other messages in the batch still run.
- outer, per poll — Gmail being unreachable or OAuth failing logs and sleeps instead of
  killing the process.

The loop is therefore the only thing that must stay alive, and it has no state of its
own to lose.

## Authentication

Gmail access uses an OAuth refresh token, not a service account, because the mailbox is
an ordinary Google account.

`scripts/get_refresh_token.py` is run once by hand: it opens a browser consent screen
with `credentials.json` from Google Cloud and prints the client id, client secret and
refresh token for `.env`. At runtime `Gmail.__init__` exchanges that refresh token for a
short-lived access token on demand; no access token is ever stored.

The single scope is `gmail.modify` — read, send and relabel, but not delete.

## Models

Two models, chosen per task, both configurable in `.env`:

| Setting | Default | Used for |
|---|---|---|
| `CLASSIFIER_MODEL` | `anthropic:claude-haiku-5-5` | A cheap pass over every email: is this support, spam, or something a human must see. |
| `AGENT_MODEL` | `anthropic:claude-sonnet-5-5` | Drafting the actual reply, only for mail that survives the classifier. |

They are called from `app/ai/classifier.py` and `app/ai/agent.py`. The split exists so the expensive model runs on a fraction of the
volume. `pydantic-ai-slim` is the agent framework, and `pydantic-evals` is in the dev
group to score the agent's replies offline.

### Structured output

Models will return typed objects, not free text. `app/ai/schemas.py` defines them, so the
pipeline can branch on fields and an invalid answer is rejected before anything acts on it.
`decide()` runs everything below:

```
email ──► CLASSIFIER_MODEL ──► Classification
                                 ├── attachments or needs_human ──► escalate
                                 └── section
                                        │
                                        ▼
                               AGENT_MODEL  ◄──tools──►  db.list_sections()
                                        │                db.get_section()
                                        ▼
                               check_reply()  ──► AgentReply  (+ Issue ──► rules.py)
                                                   │
                                                   ▼
                                  checks in decide() ──► Decision ──► reply / escalate
```

The agent looks facts up itself instead of being handed one section, because a question can
span two topics, such as a shelving problem that also needs the warranty rules.

The model proposes and code decides. `check_reply()` rejects empty replies, any mention of
AI, and drafts that skip the step the rules require. `AgentReply` reports whether it had
enough information and whether it promises an action, and `decide()` turns a risky draft into
an escalation. Those are the model's own claims: a safeguard, not a guarantee.

**One agent, not one per product.** Paddle boards and shelving differ mostly in the steps to
follow, and those live in `rules.py` as plain Python. Separate agents would add prompts to
maintain and make a wrong classification more costly. Worth revisiting if there are many more
products, or if tests show the agent mixing them up.

**Two kinds of AI failure.** An invalid answer is escalated, because a colleague can help right
away. An API or network error is raised, and the pipeline sorts it:

- **The AI service is down** (`AI_SERVICE_DOWN` in `pipeline.py`: connection error or timeout,
  rate limit, overloaded, 5xx). The email is not at fault, so the try does not count against its
  three, the poller stops the batch, and it waits longer after each failed poll, up to 15
  minutes. The emails stay in the queue and are handled when the service is back.
- **Any other error** counts as one of the email's three tries. After the third, the email gets
  `needs-human`, so a failure is never silent.

Evals run one case at a time: `decide()` uses `run_sync`, and cases in parallel threads would
share one HTTP client across several event loops, which causes connection errors.

## Deployment

Render's free plan, with Supabase as it is.

```
cron-job.org ── GET /health every 10 min ──┐   keeps the free service awake
                                           ▼
browser ── HTTPS ──►  Render web service (Docker, free, 1 process)
                       uvicorn app.main:app
                         /health, /api/... , dashboard
                         thread: poller.run_forever()   (RUN_POLLER=true)
                                           │
                                           ▼
                       Supabase Postgres, via the session pooler (IPv4)
```

- **One process.** The free plan has web services only, no background workers, so the poller
  runs as a thread of the web app. `POLL_LOCK` keeps it and the dashboard's "Check inbox now"
  from polling at once.
- **Staying awake.** A free web service sleeps after 15 minutes without requests, and a
  sleeping service polls nothing. An outside ping to `/health` every 10 minutes prevents that.
  It uses about 744 of the 750 free hours a month, so this must be the only free web service
  in the Render workspace.
- **Restarts are safe.** Render restarts the container on every deploy and at other times. An
  email being handled at that moment keeps its `processing` claim; after 10 minutes
  (`db.STALE_CLAIM`) a poll takes it over and checks Gmail first, so it is neither lost nor
  answered twice.
- **Database.** Supabase's direct connection is IPv6 only and Render is IPv4, so
  `DATABASE_URL` is the session pooler string (user `postgres.<ref>`, port 5432).
- **Secrets** are Render environment variables, never in the image or the repo.
- **The dashboard is public.** Anyone with the URL reaches the login form, so
  `DASHBOARD_PASSWORD` must be long and random.

## Directory map

```
app/
  __init__.py     marks the package
  config.py       settings from .env
  gmail.py        Gmail client + MIME helpers
  db.py           every Postgres query
  pipeline.py     per-email handling  ← calls ai/decide.py
  poller.py       the loop; entry point of the product
  ai/
    decide.py       runs the AI steps, returns one Decision
    classifier.py   sorts an email thread
    agent.py        writes the reply using the knowledge base
    rules.py        next step for a product problem, in plain Python
    schemas.py      shapes of the AI's answers
  main.py         FastAPI app: health check, dashboard API, serves the dashboard,
                  and runs the poller in a thread when RUN_POLLER=true
dashboard/        React + shadcn/ui admin dashboard; FastAPI serves its build (dist/)
scripts/
  get_refresh_token.py   one-off OAuth consent flow
  gmail_check.py         manual smoke test against the real mailbox
  seed_knowledge.py      copies knowledge_base/*.md into Postgres
knowledge_base/   support content, one Markdown file per section
supabase/
  config.jsonc           local Supabase CLI configuration
  migrations/            schema, applied in filename order
Dockerfile        builds the dashboard, then the Python image
render.yaml       Render Blueprint: one free web service
learning.md       file-by-file explanation of the code
ARCHITECTURE.md   this file
.env              secrets (git-ignored)
.env.example      template
```

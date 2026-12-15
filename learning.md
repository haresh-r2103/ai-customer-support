# Learning log

A running explanation of this project. New files and methods are added here in the same change that creates them.

The app is an AI customer-support inbox. So far it polls Gmail on a loop, skips automated mail, records each conversation in Postgres, and uses the AI steps in `app/ai/` to either answer the customer or hand the email to a colleague.

See [ARCHITECTURE.md](ARCHITECTURE.md) for how the pieces fit together.

## `pyproject.toml`

Project metadata and dependencies.

- `fastapi` — HTTP app. Today it only serves `/health`.
- `google-api-python-client` and `google-auth` — talk to Gmail.
- `psycopg` — Postgres driver. Used by `app/db.py`.
- `pydantic-ai-slim` — agent framework. Used by `classifier.py` and `agent.py` in `app/ai/`.
- `pydantic-settings` and `python-dotenv` — load settings from `.env`.
- Dev extras: OAuth helper (`google-auth-oauthlib`), notebooks, and evals.

## `app/config.py`

Loads configuration once and exposes it as `settings`.

`load_dotenv()` reads `.env` into the process so both this app and Pydantic AI can see keys such as `ANTHROPIC_API_KEY`.

`Settings` is a `BaseSettings` class. Field names map to environment variables (`google_client_id` → `GOOGLE_CLIENT_ID`). Required fields have no default: Google credentials and `database_url`. The rest have defaults:

| Field | Default | Role |
|---|---|---|
| `classifier_model` | `anthropic:claude-haiku-5-5` | Cheap model for sorting mail. Used by `app/ai/classifier.py` |
| `agent_model` | `anthropic:claude-sonnet-5-5` | Model that drafts replies. Used by `app/ai/agent.py` |
| `poll_interval_seconds` | `60` | How often to check the inbox. Used by `app/poller.py` |
| `dashboard_username` | `admin` | Dashboard login (not wired up yet) |
| `dashboard_password` | empty | Dashboard login |

`settings = Settings()` builds that object at import time. Missing required env vars fail immediately.

## `app/main.py`

The FastAPI app.

- `app` — the application object, titled "AI customer support".
- `health()` — `GET /health` returns `{"status": "ok"}`. Used to check that the server is up.

## `app/__init__.py`

Empty. It marks `app` as a Python package so `from app.config import settings` works.

## `app/gmail.py`

The Gmail client. It does not decide what to reply. It signs in, finds new mail, reads threads, sends a reply in the same conversation, and applies labels.

Constants:

- `SCOPES` — `gmail.modify`, so the app can read, send, and change labels.
- `PROCESSED_LABEL` — `ai-processed`. Mail with this label is skipped next time.
- `ESCALATED_LABEL` — `needs-human`. A person should take the thread.

### `Gmail`

`__init__` builds Google credentials from the refresh token in settings (no access token is stored; Google issues a fresh one from the refresh token). It creates a Gmail v1 client, stores `users` for shorter calls, reads this mailbox's address into `self.address`, and calls `_ensure_labels()`.

`_ensure_labels()` lists existing labels and creates `ai-processed` and `needs-human` if they are missing. Returns `{label name: label id}`.

`list_new_message_ids(max_results=10)` searches `in:inbox` and excludes `ai-processed`. Returns up to 10 message ids.

`get_message(message_id)` fetches one message in full format (headers, body parts, labels).

`get_thread(thread_id)` fetches every message in that conversation.

`add_label(message_id, name)` adds one of the two known labels by id.

`is_escalated(thread)` is true when any message in the thread already has `needs-human`.

`find_reply(message)` returns the reply this mailbox already sent to that exact message, or `None`. It looks through the thread for a `SENT` message whose `In-Reply-To` contains the original's `Message-ID`. Matching on the message rather than the thread means a customer's follow-up still gets its own reply.

`send_reply(message, body)` builds a plain-text reply:

- `To` is `Reply-To` if present, otherwise `From`.
- Subject gets a `Re:` prefix when it does not already have one.
- `In-Reply-To` and `References` point at the original `Message-ID`, and `threadId` is sent with the message, so Gmail keeps it in the same thread.
- `Auto-Submitted: auto-replied` marks the mail as machine-written (RFC 3834), so other auto-responders know not to answer it.
- The raw RFC822 bytes are URL-safe base64, which is what the Gmail send API expects.

### Helpers

`get_headers(message)` turns the header list into a dict with lowercased names (`from`, `subject`, `message-id`).

`get_body(message)` walks MIME parts and returns the first `text/plain` body. If none exists, it returns Gmail's short `snippet`.

`has_attachments(message)` is true when any MIME part has a filename.

`strip_quoted(text)` drops quoted history that mail clients append: lines starting with `>`, and everything from an `On … wrote:` line downward. The model then sees the new text only.

`format_thread(thread, own_address)` renders the thread oldest-first as plain text. The first line is the subject. Each message is labeled `Harbor & Pine support` when the sender contains this mailbox address, otherwise `Customer`. Bodies go through `strip_quoted`.

## `app/db.py`

Every Postgres read and write. It is the database sibling of `gmail.py`: it holds no
judgement, just the SQL. `pipeline.py` calls the event, ticket and message functions;
`scripts/seed_knowledge.py` uses `connect()`; and `app/ai/agent.py` calls the two knowledge
base readers.

Each write function matches one step of the per-email flow, and each is written to be safe to
run twice, because the poller retries.

`connect()` returns a connection with two settings:

- `autocommit=True` — every `execute` commits on its own. There are no explicit
  transactions, so each function below is atomic *by itself* but not with its neighbours.
- `row_factory=dict_row` — rows come back as dicts, so `row["id"]` works instead of
  `row[0]`.

### `start_event(gmail_message_id)`

Claims a message, and the most interesting query in the file. Returns the
`{id, attempts, result}` row, or `None` when the message must not be handled.

```sql
insert into events (gmail_message_id) values (%s)
on conflict (gmail_message_id) do update
  set attempts = events.attempts + 1, status = 'processing', error = null
  where events.status = 'failed'
returning id, attempts, result
```

Three cases fall out of it:

| State of the message | What happens | Returns |
|---|---|---|
| Never seen | the `insert` succeeds | `{id, attempts: 1}` |
| Seen, `status = 'failed'` | the `do update` runs: attempts +1, back to `processing`, error cleared | `{id, attempts: n+1}` |
| Seen, `processing` / `processed` / `skipped` | the `where` blocks the update, so no row changes | `None` |

The trick is the `where` on the `do update`. `returning` only yields rows that were
actually inserted or updated, so a blocked update produces no row and `fetchone()` gives
`None`. One statement therefore answers "is this mine to work on?" with no read-then-write
race: two pollers running at once cannot both get a row for the same message.

This is what closes the double-send gap described in
[ARCHITECTURE.md](ARCHITECTURE.md) — the claim is written *before* the reply is sent,
rather than the Gmail label being written after.

`result` is empty on a first attempt. On a retry it holds the decision that an earlier attempt
stored with `save_decision()`, if it got that far.

### `save_decision(event_id, decision)`

Stores the AI's decision in `events.result` **before** the reply is sent. If something fails
after sending, the retry reads it back instead of asking the AI again. `finish_event()`
overwrites it with the final result.

### `finish_event(event_id, status, result)`

Marks the work done: sets `status`, stores `result` as `jsonb` via `psycopg`'s `Jsonb`
wrapper (which is what turns a Python dict into a JSON parameter), and stamps
`processed_at = now()`.

### `fail_event(event_id, error)`

Sets `status = 'failed'` and the error text. Deliberately does **not** set
`processed_at`, because the message is not finished — `start_event` will pick it up again
on the next poll.

### `release_event(event_id, error)`

Like `fail_event()`, but also takes one off `attempts`, so the failed try does not count.
The pipeline calls it when the AI service is down: the email did nothing wrong, and an
outage must not use up its three tries. Because `start_event()` adds the one back on the
next poll, `attempts > 1` still means exactly "an earlier try may have sent a reply". A try
that hits this path never gets as far as sending.

### `upsert_ticket(gmail_thread_id, customer_email, subject)`

Finds or creates the ticket for a thread and returns its `id`.

The `on conflict ... do update set updated_at = now()` looks pointless but is not: with
`do nothing`, Postgres returns no row on a conflict, so `returning id` would come back
empty and the caller would have to issue a second `select`. Touching `updated_at` forces
a row to be returned, so finding and creating take the same single round trip.

On conflict the `customer_email` and `subject` are left alone — the first message in a
thread sets them.

### `update_ticket(ticket_id, status, category=None, proposed_action=None)`

Writes the classifier's and agent's conclusions. Note the two columns behave differently:
`category = coalesce(%s, category)` keeps the existing value when `None` is passed, while
`proposed_action = %s` overwrites with `None`. So a category survives a later update but a
proposed action is cleared unless given again.

### `save_message(ticket_id, gmail_message_id, direction, from_address, body)`

Appends one email to a ticket, in either direction. `on conflict (gmail_message_id) do
nothing` makes a repeat harmless, which is what lets the whole pipeline be retried.

### `list_sections()`

Returns the section names in `knowledge_base`, alphabetically and without repeats, for
example `["brand-and-tone", "escalation-rules", ...]`. It is a table of contents: the
agent can see which topics exist without loading all the text.

### `get_section(section)`

Returns every entry in one section as a list of `{title, content}` dicts. `order by id`
gives the order they were first inserted, which normally matches the order in the source
file; a heading added later comes last, wherever it sits in the file. An unknown section
returns an empty list, not an error.

**Why two functions instead of one that returns everything?** The agent can
check the list of topics, then load only the one it needs. For a question about a leaking
board it reads `paddle-boards` and skips `shelving`. Each model call stays smaller and
cheaper, and the model sees fewer irrelevant facts.

### Known gaps

Three things this file does not handle yet:

- **A crash leaves a message stuck.** If the process dies mid-handling, the row stays at
  `status = 'processing'` and `start_event` will return `None` for it forever. Recovering
  needs a timeout in that `where` clause, something like
  `or (events.status = 'processing' and events.created_at < now() - interval '10 minutes')`.
- **No transaction spans two calls.** With `autocommit=True`, a crash between
  `upsert_ticket` and `save_message` leaves a ticket with no message in it.
- **A new connection per call.** Every function opens and closes its own connection, so a
  single email costs several TCP and TLS handshakes to a hosted database. Fine at one
  email a minute; the fix is one connection or a pool held by the poller.

## `app/guards.py`

One function, and the reason it exists is that the app now sends mail.

`skip_reason(message, headers, own_address)` returns a string saying why the bot must
**not** answer a message, or `None` when it may. It is pure: no network, no database,
just the message dict and headers that `gmail.py` already produced. That is why it is its
own module rather than a few `if`s inside `process()` — it can be tested against
handmade header dicts without a mailbox.

Four checks, in order:

| Check | Catches |
|---|---|
| `"SENT" in message["labelIds"]` | mail this account sent, including the bot's own replies |
| `From` address equals `own_address` | the same thing again, when the label is absent |
| `Auto-Submitted` header present and not `no` | other robots: autoresponders, bounces, vacation replies |
| `Precedence: bulk` / `list` / `junk` | newsletters and mailing lists |

### Why this matters: mail loops

Without these checks, one out-of-office autoresponder is enough to hang the system. The
bot answers the customer, the customer's vacation responder answers the bot, the bot
answers the responder, and the two machines email each other until someone notices. Both
sides burn API quota and the mailbox fills with noise.

`Auto-Submitted` is the standard defence, defined in RFC 3834 for exactly this purpose.
The header is absent on ordinary human mail, which is why the check defaults to `"no"`:
absent means "a person sent this". Anything else — `auto-replied`, `auto-generated` — is
a machine, and machines do not get answered.

`Precedence` is the older, informal convention that predates it. Mailing lists and bulk
senders still set it, so both are worth checking.

The first two checks are belt and braces for the same hazard: the bot replying to itself.
A reply lands in its own thread, so if that message ever came back through
`list_new_message_ids()`, the `SENT` label stops it, and the `From` comparison stops it
even if Gmail's labelling surprises us.

The other half of RFC 3834 is marking what *we* send. `send_reply()` in `gmail.py` does
that, so two copies of this bot would not answer each other.

### What it does not guard

- **It does not check whether a human has taken the thread.** That needs the whole thread, so
  `process()` does it with `gmail.is_escalated(thread)`.
- **It does not look at the sender's local part**, so mail from a `no-reply@` address that
  sets no headers still gets a reply into the void. Most such senders do set
  `Auto-Submitted`, so this is a small hole.

## `app/pipeline.py`

What happens to one email. The poller finds the work; this file decides what to do with
it, and it is the only module that imports both `gmail.py` and `db.py`.

It is split in two on purpose:

- `handle_message()` — **bookkeeping.** Claiming, labelling, recording the outcome,
  retry policy. Knows nothing about support.
- `process()` — **the work.** Everything that is specific to handling a customer email.
  Returns `(status, result)` and lets exceptions escape.

The split means the retry and claim logic is written once and does not have to be
revisited when `process()` changes.

- `MAX_ATTEMPTS = 3` — how many times one email may be tried before it goes to a colleague.
- `AI_SERVICE_DOWN` — the pydantic-ai errors that mean the AI service, not the email, is the
  problem: `ModelConnectionError` (no connection, dropped stream, timeout),
  `ModelRateLimitError` (429), `ModelUnavailableError` (overloaded) and `ModelServerError`
  (5xx). Waiting fixes all four. Other API errors, such as a 400 for one oversized email, are
  left out on purpose: they belong to that email, and treating them as an outage would stall
  the poller on it forever.

### `handle_message(gmail, message_id)`

```
db.start_event(message_id)
├── None  → already claimed, done, or in flight
│          add ai-processed, return
└── row   → try process()
           ├── ok              → add ai-processed, finish_event(), log
           ├── AI_SERVICE_DOWN → release_event()   (this try does not count)
           │                     re-raise, the poller backs off
           └── other error     → fail_event()
                                 attempts >= 3 ?  add needs-human + ai-processed
                                 re-raise
```

By the time a `ModelConnectionError` arrives, the Anthropic SDK has already retried twice
with a short backoff. So it means a few seconds of failure in a row, not one dropped packet.

**The claim comes first.** `start_event()` is called before the message is even fetched,
so the database — not the Gmail label — is what stops an email being handled twice. This
is the inversion described in [ARCHITECTURE.md](ARCHITECTURE.md): the label is now a
convenience for whoever reads the mailbox, not the safety mechanism.

**The `None` branch labels and returns.** `start_event()` returns `None` when the message
is already `processing`, `processed` or `skipped`. Labelling it here reconciles the two
systems: the database already considers the message handled, so the missing Gmail label
is caught up and the message stops coming back in `list_new_message_ids()`.

**On failure the exception is re-raised.** `fail_event()` records it in Postgres, then the
`raise` lets it reach the poller's own `try/except`, which logs the traceback. Two
records of the same failure, deliberately: one queryable, one in the log.

**Giving up hands the email to a colleague.** On the third attempt the message gets
`needs-human` as well as `ai-processed`. It leaves the work queue instead of being retried
forever, and a colleague sees it in Gmail. Before, it only got `ai-processed`, so the customer
never heard back and only a `failed` row in `events` showed it. `needs-human` also makes
`is_escalated()` skip later messages in the thread until a colleague removes the label.

`MAX_ATTEMPTS` works because `start_event()` returns the attempt count *after* incrementing
it: attempt 1 returns 1, the retry returns 2, the next returns 3, and `3 >= 3` ends it.
Three tries in total.

### `process(gmail, message_id, event)`

The work for one email:

1. Fetch the message and its headers.
2. `skip_reason(...)` from `guards.py`. If it gives a reason, stop and return `skipped`,
   **before** any ticket is created. A newsletter leaves an `events` row and nothing else.
3. `db.upsert_ticket(...)` finds or creates the ticket, keyed on Gmail's `threadId`, and
   `db.save_message(..., "in", ...)` stores the email. `parseaddr` turns
   `Jane Roe <jane@example.com>` into just the address.
4. On a retry only, `gmail.find_reply(message)` checks whether a reply already went out. See
   below.
5. `gmail.is_escalated(thread)`: if a colleague owns the thread, stop and return `skipped`.
6. `decide(...)` runs the AI steps on the whole conversation.
7. `db.save_decision(...)`, then `gmail.send_reply(...)`. The order matters.
8. `db.save_message(..., "out", ...)` stores the reply.
9. Escalated: add the `needs-human` label and set the ticket to `escalated` with the
   `proposed_action`. Otherwise: set it to `answered`. `category` is the section.

### Bug we fixed: a customer could get two replies

**What happened:** when `decide()` was connected, the check in step 4 was lost. In a
simulation, the database failed just after the reply was sent. The email was marked as
failed, the next poll started again from the top, and the customer got a second reply.

It is like posting a letter, failing to tick "sent" on your list, and posting it again later.

**How we fixed it:** on a retry, look in Gmail first. There are three cases:

| Reply in Gmail? | Saved decision? | What it means | What we do |
|---|---|---|---|
| no | either | nothing was sent | run the AI and send |
| yes | yes | we sent it, then something failed | send nothing, finish the saving |
| yes | no | a colleague answered by hand | send nothing, return `skipped` |

**Why ask Gmail and not our own database?** The failure is "the reply went out but the
database write failed", so the database is the one place that cannot know.

**Why save the decision first?** The reply alone does not say whether the ticket should be
`answered` or `escalated`, or what `proposed_action` was. Asking the AI again would cost
money and could give a different answer from the one the customer received.

**Why does this come before the `is_escalated()` check?** We may have added `needs-human`
ourselves just before failing. Checked the other way round, the retry would stop there and
the ticket would never become `escalated`.

We tested a failure at each of these steps offline. The customer got one reply every time,
or none from us when a colleague had already answered.

### How it answers a customer who wrote before

The AI has no memory between emails. What it knows is the text it is given each time.

- **Reply in the same thread:** `get_thread()` fetches every message and `format_thread()`
  turns them into one text, oldest first. The AI reads the whole conversation, including our
  own replies, and the same ticket is updated.
- **Thread owned by a colleague:** the AI stays silent while any message has `needs-human`.
  The customer's message is still saved. Removing the label hands the thread back.
- **A new email instead of a reply:** Gmail starts a new thread, so it gets a new ticket and
  the AI sees nothing from before. `tickets.customer_email` could link them, but nothing uses
  it that way yet.

### Rough edges

- **A stuck message is silently dropped.** If a process dies mid-handling, the row stays
  at `status = 'processing'` and `start_event()` returns `None` forever. The `None` branch
  then labels the message, so it also leaves the inbox queue. The email is neither
  answered nor visible anywhere except as a stale row. The fix belongs in `db.py`: a lease
  timeout that lets `processing` rows older than a few minutes be re-claimed.
- **Nothing surfaces an abandoned message.** After three failures the mail is labelled and
  forgotten; only a query against `events` would find it. The `needs-human` label exists
  and would be the honest thing to apply instead.
- **Nothing alerts a colleague to a new message in their thread.** It is labelled
  `ai-processed` and saved, but they only see it by looking at the inbox.
- **A ticket answered by hand stays `open`.** The `skipped` result does not update it.

## `app/ai/schemas.py`

Defines the exact shape of the answers the AI must give back. `classifier.py` uses
`Classification`, and `agent.py` uses `AgentReply` with `Issue` inside it.
`rules.py` reads `Issue`, and `decide.py` returns a `Decision`.

**Why it exists:** a model normally returns free text, which code cannot reliably act on.
Given one of these Pydantic classes as its output type, Pydantic AI asks the model for
those fields and validates what comes back. An invalid value, such as a made-up section, is
rejected, and the model can be asked to try again. The `Field(description=...)` texts are
sent to the model too, so they work as instructions as well as documentation.

`Section` is the list of allowed topics: `paddle-boards`, `shelving`,
`returns-and-warranty`, `shipping` and `other`. The first four match files in
`knowledge_base/`. `brand-and-tone` and `escalation-rules` are left out because they are
rules for the agent, not topics a customer writes about.

### `Classification`

What the email is about. Returned by `classify()` in `classifier.py`.

- `section` — the topic, which is also the name to pass to `get_section()`.
- `language` — the language of the latest customer message.
- `needs_human` — true when an "Always escalate" rule applies.
- `reason` — one sentence explaining the choice.
- `acknowledgement` — a short note in the customer's language saying a colleague replies.

### `Issue`

The details of a product problem, so code can work with them instead of rereading the email.

- `product` and `problem` — each limited to a fixed list, for example `slow-leak` or
  `missing-hardware`.
- `order_number` and `days_since_delivery` — `None` when the customer did not say.
- `valve_checked` — whether the customer already did the valve check for slow leaks.
- `part_numbers` — damaged panels, for example `HP-S3-04`.

The class accepts a `product` and `problem` that do not belong together, such as a paddle
board with `damaged-panels`. `rules.py` sends those to a person.

### `AgentReply`

The drafted answer. Returned by `write_reply()` in `agent.py`.

- `action` — `reply` or `escalate`.
- `reply` — the email text.
- `reasoning` — which knowledge base entries were used, and why.
- `enough_information` — the "never guess" rule as a yes/no value.
- `promises_an_action` — the "never promise a refund, shipment..." rule as a yes/no value.
- `issue` — an `Issue` when a product problem is reported, otherwise `None`.
- `customer_steps` — what the reply asks the customer to do: `valve-check`, `ask-details`,
  both, or nothing. `check_reply()` compares it with the step `rules.py` picks.

The two yes/no fields let code stop a bad reply before it is sent. They are the model's own
judgement, so they reduce the risk but do not remove it.

### `Decision`

What the app will actually do: `action`, `section`, `reply`, `reason` and an optional
`proposed_action`. Our own code fills it in, in `decide.py`, after checking the
model's answer. The model never sees this class.

### Good to know

- `other` has no knowledge base file, so the agent has nothing to look up for it. The
  classifier is told to set `needs_human` for those emails, but no code enforces it.
- `action` is `reply` / `escalate`, but `tickets.status` only accepts `open` / `answered` /
  `escalated`. `process()` in `pipeline.py` translates one into the other.

## `app/ai/classifier.py`

Reads an email thread and decides what it is about and whether a person must handle it.
`decide()` in `decide.py` calls it first.

`INSTRUCTIONS` is the prompt. It describes each section, lists when to set `needs_human`,
and says how to write the acknowledgement. A request for a return or refund belongs to
`returns-and-warranty`, whatever the product, as do questions about how returns, refunds and
the warranty work. Otherwise a damaged or incomplete product belongs to its product section,
even when the warranty may apply.

`classifier` is a Pydantic AI `Agent`, built once at import time from
`settings.classifier_model`. `output_type=Classification` is what makes it return a checked
object instead of free text.

`classify(thread)` sends the thread to the model and returns the `Classification`. The input
is meant to be the text from `format_thread()` in `gmail.py`. Each call is a paid API request
and needs `ANTHROPIC_API_KEY`. `run_sync` waits for the answer, which suits the poller
because it handles one email at a time.

Two things to know:

- **The escalation rules exist twice**, in this prompt and in
  `knowledge_base/escalation-rules.md`. Changing one does not change the other.
- **Attachments are not covered.** `escalation-rules.md` says to escalate them, but the
  prompt does not, and the model only sees text. `decide()` handles them instead, through its
  `has_attachments` argument.

## `app/ai/agent.py`

Writes the answer to a customer email, using facts from the knowledge base. `decide()` in
`decide.py` calls it after the classifier.

The classifier makes one model call and returns a label. This one is an *agent*: it can call
functions ("tools") in a loop, reading what it needs before it answers.

```
write_reply(thread, section)
   → the model calls get_section("brand-and-tone"), get_section("escalation-rules"), ...
   → each tool runs a query in db.py and hands the text back
   → the model returns an AgentReply
   → check_reply() accepts it, or sends it back once to be fixed
```

`INSTRUCTIONS` is the prompt: which sections to read, to answer only from them, when to fill
in `issue`, what never to promise, when to escalate, and how to write. The tone and
escalation rules are read from the database, so editing and re-seeding them changes the
agent without a code change.

`support_agent` is the Pydantic AI `Agent`, built at import time from
`settings.agent_model`, with `AgentReply` as its output type.

### Tools

`@support_agent.tool_plain` makes a function callable by the model. The docstring is sent to
the model as the tool's description. `tool_plain` means the function needs no run context.
Both tools only read, and both log each call, so the log shows what a reply was based on.

- `list_sections()` returns the section names from `db.list_sections()`.
- `get_section(section)` returns a section as text, with each title as a `##` heading. For an
  unknown section it raises `ModelRetry`, which is not a crash: the message goes back to the
  model so that it can correct itself.

### `check_reply(ctx, output)`

Runs on every answer before `write_reply()` returns it. It makes three checks: the reply is
not empty, does not mention AI, and matches the rules. It rejects an empty reply when the
action is `reply`, and any text containing "AI", "artificial intelligence" or "knowledge
base". This enforces the rule in code, because a prompt alone can be ignored.

"AI" only matches in capitals, because lowercase "ai" is an ordinary word in French ("j'ai",
"I have") and Italian ("to the"), and the agent replies in the customer's language. The two
longer phrases match in any case. The cost is that a lowercase "ai" in English gets through.

The third check is for product problems. The agent writes its draft before `rules.py` has
picked a step, so the two could disagree. When the step is `valve-check` or `ask-details` and
`customer_steps` does not include it, the model is told the right step and writes the reply
again. `customer_steps` is the model's own claim, so this makes a mismatch unlikely, not
impossible.

### `write_reply(thread, section)`

The function for other code to call. It puts the classifier's section above the thread text,
runs the agent, and returns the `AgentReply`. It sends nothing. Each run makes several paid
model calls and needs `ANTHROPIC_API_KEY`.

### Error we hit: French replies were rejected

**What happened:** in a test with a fake model, a normal French reply, "Bonjour, j'ai vu votre
message", made the agent fail with:

```
UnexpectedModelBehavior: Exceeded maximum output retries (1)
```

**Why:** `check_reply()` searched for the word "AI" and ignored case:

```python
re.search(r"\b(AI|artificial intelligence|knowledge base)\b", output.reply, re.IGNORECASE)
```

`\b` marks the edge of a word, and an apostrophe counts as an edge. So the "ai" in "j'ai" was
seen as a separate word and matched "AI". The reply was rejected, the model's second try was
also French and was rejected too, and with only one retry allowed the run stopped. The error
names the retry limit, not the real cause, which was the pattern.

**How we fixed it:** ignore case only for the two longer phrases, and match "AI" only in
capitals:

```python
re.search(r"\bAI\b|(?i:\b(artificial intelligence|knowledge base)\b)", output.reply)
```

`(?i:...)` ignores case only inside its brackets, unlike `re.IGNORECASE`, which applies to the
whole pattern.

**How we checked it:** French, Italian and English replies are now accepted, and replies that
mention AI or the knowledge base are still rejected. The French reply that failed now gets
through the whole agent.

**Lesson:** the agent answers in the customer's language, so test any rule about words in more
than one language.

### Known gaps

- **Only one retry.** Pydantic AI's default is one. A second bad answer, or a second lookup
  of a missing section in a row, raises `UnexpectedModelBehavior`. `decide()`
  turns that into an escalation, so more retries would mean fewer emails for colleagues.
- **Risky drafts are returned, not blocked.** A reply with `promises_an_action=True` or
  `enough_information=False` passes `check_reply()`. `decide()` checks both, so
  other code should call `decide()`, not `write_reply()`.

## `app/ai/rules.py`

Picks the next step for a product problem. The model reports the problem as an `Issue`, and
plain Python decides what happens. There is no AI and no database here, so the same problem
always gets the same step, and it can be tested for free.

**Why not let the model decide?** "New board within 30 days, patch kit after" is a fixed rule.
An `if` gets it right every time; a model only usually does. This is also why one agent
handles both products: the steps that differ between them live here, not in the prompt.

`next_step(issue)` is the policy from "Problems and what happens next" in the knowledge base:

| Product | Problem | Step |
|---|---|---|
| Paddle board | missing accessory | `ship-part` |
| Paddle board | slow leak, valve not checked | `valve-check` |
| Paddle board | slow leak, valve checked, delivery date unknown | `ask-details` |
| Paddle board | slow leak, valve checked, up to 30 days | `new-board` |
| Paddle board | slow leak, valve checked, over 30 days | `patch-kit` |
| Shelving | missing hardware | `ship-hardware-kit` |
| Shelving | wrong finish | `exchange` |
| Shelving | damaged frame | `full-replacement` |
| Shelving | damaged panels, no part numbers | `ask-details` |
| Shelving | 1 or 2 damaged panels | `ship-panels` |
| Shelving | 3 or more damaged panels | `full-replacement` |
| Any | split seam, or a mismatch | `escalate` |

`resolve_issue(issue)` is the function to call. It runs `next_step()`, then returns
`ask-details` instead when we would have to send something but have no order number.

`CUSTOMER_STEPS` holds `valve-check` and `ask-details`, where the customer acts next. For
every other step a colleague takes over.

### Known gaps

- **Board size and shelf model are not asked for**, although the policy needs them. `Issue`
  has no field for either, so `ship-hardware-kit` cannot say whether that is HK-S or HK-C.
- **The missing accessory is not recorded**, so `ship-part` does not say which part.
- **Part numbers are not checked.** The same panel listed three times counts as three, and
  any text is accepted as a part number.
- **Days are not checked.** A negative number gives `new-board`, and a board outside the
  2-year warranty still gets `patch-kit`.
- **`valve_checked` only says the check was done**, not that the board still leaks.
- **The policy exists twice**, here and in `knowledge_base/`. Change both together.

## `app/ai/decide.py`

Runs all the AI steps for one email and returns a single `Decision`: send this reply, or hand
the email to a colleague. `process()` in `pipeline.py` calls it.

### `decide(thread, has_attachments=False)`

It calls `classify()`, then makes these checks in order. The first one that applies wins:

| # | Check | Result |
|---|---|---|
| 1 | The email has attachments | escalate |
| 2 | The classifier says a person is needed | escalate |
| | *The agent writes a draft with `write_reply()`* | |
| 3 | The agent gave no valid reply | escalate |
| 4 | The agent chose to escalate | escalate |
| 5 | The knowledge base has no answer | escalate |
| 6 | The rules say a colleague handles this problem | escalate |
| 7 | The rules picked a step for us, such as `new-board` | escalate |
| 8 | The draft promises an action | escalate |
| | None of these | send the agent's reply |

`escalate(reason, proposed_action=None)` is a small function inside `decide()` that builds the
escalation. The customer gets the classifier's acknowledgement, not the agent's draft. That
is why `classify()` runs even for emails with attachments: the acknowledgement has to be in
the customer's language.

Checks 1 and 2 come before the agent, so those emails never pay for the larger model.

### `describe_action(step, issue)`

Builds the text for `proposed_action`: the step, then the part numbers, order number and days
since delivery that are known. For example `ship-panels: HP-S3-04, order 112-...`. A colleague
can act on that without rereading the email. The step always comes first, before the colon.

### Four problems we fixed

1. **An invalid AI answer crashed it.** After two bad answers, `write_reply()` raises
   `UnexpectedModelBehavior`. In the pipeline that would mean three tries and then a dropped
   email. Now it is logged and escalated. API and network errors are still raised on
   purpose, because trying again later can fix those.
2. **The suggested action got lost.** When the agent itself escalated, the rules never ran, so
   a colleague did not see `new-board`. The step is now worked out first and included in
   checks 4, 5 and 7.
3. **The draft could disagree with the rules.** `check_reply()` in `agent.py` now compares them.
4. **A split seam gave `proposed_action="escalate"`**, which says nothing. It is now `None`,
   and the reason names the problem.

We checked every path above with fake models, which cost nothing.

### First test with the real AI

Question: "Panel 4 of my HP-S3 is cracked", with an order number. The outcome was right: the
agent worked out part `HP-S3-04`, and the rules sent it to a colleague as `ship-panels`. It
also showed two problems that fake models could not:

1. **The classifier chose `returns-and-warranty` instead of `shelving`.** The agent recovered by
   looking up `shelving` itself, but the ticket would have had the wrong category. Its prompt
   described that section as covering "any product", so we narrowed it. The agent then also
   needed fewer model calls: 2 instead of 4.
2. **The colleague only saw `ship-panels`.** The part and order numbers were found, then
   dropped. `describe_action()` now includes them.

The same question now gives the right section and the full action. Two warranty and returns
questions still go to `returns-and-warranty`, and a split seam goes to `paddle-boards`. This is
a handful of runs, and a model can answer differently each time, so it is not proof of
quality. A larger set of test questions is still needed.

### First golden-set eval

The first run of `evals/run_evals.py` found that "This is the worst shelf I ever bought. I want
my money back today." went to `shelving`, 5 runs out of 5. The action, escalate, was right. The
prompt described `returns-and-warranty` as *questions about how* refunds work, and sent product
complaints to the product section, so a refund *demand* about a shelf landed in `shelving`. The
ticket's category matters to the colleague who picks it up, and refunds are a
`returns-and-warranty` matter. So the prompt now sends every return or refund request there,
whatever the product. After the change it was right 5 out of 5, and two classifier-only runs
over all 18 golden emails had every section right.

### Known gaps

- **An error in `classify()` is not caught.** There is no acknowledgement to send at that
  point, so the error is raised for the pipeline to retry.
- **The acknowledgement is not checked.** It is sent to the customer as the classifier wrote
  it, without the checks that `check_reply()` makes.

## `app/poller.py`

The long-running loop that watches the inbox. It is a separate process from the FastAPI app in `app/main.py`; the two share only the `app.config` settings and the mailbox.

`logging.basicConfig(...)` is called here, at the entry point, so every module's `logger` prints with a timestamp and level. Library code never configures logging itself.

- `poll_once()` — builds a `Gmail` client, lists new message ids, and calls `handle_message` for each. Each call is wrapped in `try/except`: one bad email is logged with its traceback and the rest still run. The exception is `AI_SERVICE_DOWN`: it is re-raised and the batch stops, because every remaining email would fail the same way. Returns how many ids were found.
- `main()` — logs the interval once, then loops forever: `poll_once()`, log a line only when something was handled, then sleep. A failure of the whole poll (for example Gmail being unreachable) is caught too, so the loop survives it and retries after the sleep.
- `MAX_BACKOFF_SECONDS = 15 * 60` — while the AI service is down, `main()` doubles its wait after each failed poll, up to this cap: with a 30-second interval that is 60, 120, 240, 480, then 900 seconds. One successful poll resets it. The emails stay unlabelled meanwhile, so nothing is lost; they are handled once the service is back.

`if __name__ == "__main__": main()` makes it runnable as `uv run python -m app.poller`.

Two layers of `try/except` are deliberate: the inner one protects the loop from one message, the outer one protects the process from one poll.

A new `Gmail` client is built on every poll, which re-runs the Google profile and label lookups each time. Fine at a 30–60 second interval; worth hoisting out if the interval drops.

## `supabase/migrations/20261213151208_create_tables.sql`

The database schema. Four tables, applied to the hosted Supabase project with
`supabase db push --remote`. `app/db.py` covers all four; `knowledge_base` is filled by
`scripts/seed_knowledge.py`.

The filename's timestamp prefix is what orders migrations and what Supabase records in
its migration history, so the file is never renamed or edited once pushed; a change to
the schema is a new migration file. See [ARCHITECTURE.md](ARCHITECTURE.md#data-model) for how they
relate.

Every table uses the same two conventions:

- `id bigint generated always as identity primary key` — an internal surrogate key.
  `generated always` means the app cannot supply its own `id`, so the sequence is the
  only source.
- Gmail's own ids (`gmail_message_id`, `gmail_thread_id`) are stored as `text` with a
  `unique` constraint. These are the *natural* keys: they are how a row is matched back
  to the mailbox, and the uniqueness is what stops the same email being recorded twice.

`timestamptz` throughout, never `timestamp` — it stores an absolute instant, so a server
in another timezone reads the same value.

### `events`

One row per email the poller picks up: the machine's own work log.

- `gmail_message_id` `unique` — doubles as a lock. Inserting before work starts means a
  second attempt on the same email hits a unique violation instead of processing twice.
- `status` — `processing` → `processed` / `skipped` / `failed`, enforced by a `check`
  constraint rather than an enum type, so adding a state later is an `alter table`
  rather than a type migration.
- `attempts` — starts at 1 and is incremented on retry, so a message that keeps failing
  can be given up on.
- `error` — the exception text when `status = 'failed'`.
- `result` `jsonb` — whatever the agent decided, kept schemaless on purpose while the
  agent's output shape is still changing.
- `created_at` / `processed_at` — subtract one from the other for how long handling took.

### `tickets`

One row per conversation, keyed by `gmail_thread_id`. This is the customer-facing view:
the unit a human would open and close.

- `category` — the classifier's label. Free text, not constrained, because the label set
  is not settled.
- `status` — `open` / `answered` / `escalated`. The database version of the `needs-human`
  Gmail label, with a reason attached.
- `proposed_action` — the suggested step and its details, for a human to approve.
- `updated_at` — defaults to `now()` but has no trigger, so the app must set it on every
  update.

### `messages`

One row per email in a conversation, in both directions.

- `ticket_id` `references tickets (id) on delete cascade` — the only real foreign key in
  the schema. Deleting a ticket deletes its messages; the reverse is impossible, because
  a message cannot exist without a ticket (`not null`).
- `direction` — `in` from the customer, `out` from the agent. Both are stored, so a
  thread can be replayed from the database alone.
- `body` — the cleaned text, after `strip_quoted`, not the raw MIME.
- `messages_ticket_id_idx` — Postgres indexes a primary key and a unique column
  automatically, but not a foreign key. "Give me this ticket's messages" is the most
  common query in the app, so that index is created by hand.

### `knowledge_base`

The support content the agent answers from — refund windows, shipping times, policy.
Not linked to anything: it is reference data, read by the agent's tools. The text
is written by hand in `knowledge_base/*.md` and copied in by `scripts/seed_knowledge.py`.

- `unique (section, title)` — a composite key, so the same title can appear under two
  sections but not twice in one. The seed script relies on it to update an entry instead
  of duplicating it.

### Row level security

The last four statements enable RLS on every table. With RLS on and **no policies
written**, the Supabase API roles (`anon`, `authenticated`) can read nothing — the
default is deny.

That is intentional for now: the Python app connects straight to Postgres over
`DATABASE_URL` as the owning role, which bypasses RLS entirely, so the poller is
unaffected. A dashboard that talks to the Supabase Data API instead will need explicit
policies before it can see a single row.

## `knowledge_base/*.md`

**Why it exists:** to give real answers, the agent needs the actual policies, or it would
guess.

The support content, one file per section: `brand-and-tone`, `escalation-rules`,
`paddle-boards`, `returns-and-warranty`, `shelving` and `shipping`. Edit these files, not
the database rows, then run the seed script.

Each file starts with a `#` title for human readers. Every `##` heading after it becomes
one row: the filename is the `section`, the heading is the `title`, and the text below it
is the `content`. For example, one heading in `shipping.md` becomes:

| section | title | content |
|---|---|---|
| `shipping` | `Replacement parts` | "Replacement parts and kits ship from our own warehouse..." |

## `scripts/seed_knowledge.py`

Copies `knowledge_base/*.md` into the `knowledge_base` table. Run it by hand from the
project root after editing those files:

```sh
uv run python -m scripts.seed_knowledge
```

Both details matter. `-m` puts the project root on the import path, so `from app import db`
works; `python scripts/seed_knowledge.py` fails with `No module named 'app'`. And
`Path("knowledge_base")` is relative to the current directory.

`parse(path)` splits one file on `"\n## "` and returns a `(section, title, content)` tuple
per heading. The `[1:]` drops everything before the first `##`, which is the `#` title.

The rest runs as soon as the script starts. It opens one connection, upserts every entry,
and prints a count per file. `on conflict (section, title) do update` makes it safe to run
again: an existing entry gets the new content and a new `updated_at`.

**It never deletes.** Renaming or removing a heading or file leaves the old row behind,
and `get_section()` keeps returning it until it is deleted by hand.

## `scripts/gmail_check.py`

Manual smoke test for the Gmail client. Run it by hand; the app does not import it.

It builds a `Gmail` client, prints the connected address, then takes the newest unprocessed inbox message (`list_new_message_ids(max_results=1)`). It prints the sender, subject, and the first 500 characters of the plain-text body. It then calls `send_reply` with the fixed text "Thanks, we received your email." and prints `Reply sent`.

It assumes at least one unprocessed inbox message exists. It does not add `ai-processed`, so the same message stays eligible the next time the script runs.

## `scripts/get_refresh_token.py`

One-off script, not part of the running app. It opens a local browser login using `credentials.json` (the OAuth client file from Google Cloud) and the same `gmail.modify` scope.

`run_local_server(..., access_type="offline", prompt="consent")` forces Google to return a refresh token. The script prints `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and `GOOGLE_REFRESH_TOKEN` so they can be copied into `.env`.

## `.env.example`

Template of required environment variables. Copy it to `.env` and fill in real values. `.env` holds secrets and is not documented here.

## `.gitignore`

Keeps generated Python files, the virtualenv, `credentials.json`, and a future dashboard build out of git.

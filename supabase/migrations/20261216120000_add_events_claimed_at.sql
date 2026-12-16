-- When the current attempt claimed the event. An event still 'processing' long after this
-- was abandoned by a process that stopped mid-email, so another poll may take it over.
alter table events add column if not exists claimed_at timestamptz not null default now();

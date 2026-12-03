-- Optional ±15 minute window for scheduled uploads. Safe to run again.
alter table public.user_settings
  add column if not exists deferred_random_window boolean not null default false;

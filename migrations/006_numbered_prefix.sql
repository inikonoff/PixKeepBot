-- Optional naming templates for numbered uploads. Safe to run again.
alter table public.user_settings
  add column if not exists numbered_prefix text not null default ''
  check (numbered_prefix in ('', 'img', 'pic', 'photo'));

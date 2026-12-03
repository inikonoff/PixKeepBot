-- Apply after 002_deferred_upload.sql, before deploying the new scheduler.
-- Pending batches from older releases have no fixed destination yet.
alter table upload_queue add column if not exists account_email text;
alter table upload_queue add column if not exists folder_id text;
alter table user_settings alter column deferred_deadline set default '';

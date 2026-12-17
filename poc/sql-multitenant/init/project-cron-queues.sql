CREATE EXTENSION IF NOT EXISTS pg_cron;
CREATE EXTENSION IF NOT EXISTS pgmq;

CREATE SCHEMA IF NOT EXISTS queues;

CREATE OR REPLACE FUNCTION queues.send(queue_name text, message jsonb, sleep_seconds integer DEFAULT 0)
RETURNS SETOF bigint LANGUAGE sql SET search_path = '' AS $$
  SELECT * FROM pgmq.send(queue_name := queue_name, msg := message, delay := sleep_seconds);
$$;

CREATE OR REPLACE FUNCTION queues.send_batch(queue_name text, messages jsonb[], sleep_seconds integer DEFAULT 0)
RETURNS SETOF bigint LANGUAGE sql SET search_path = '' AS $$
  SELECT * FROM pgmq.send_batch(queue_name := queue_name, msgs := messages, delay := sleep_seconds);
$$;

CREATE OR REPLACE FUNCTION queues.read(queue_name text, sleep_seconds integer, n integer)
RETURNS SETOF pgmq.message_record LANGUAGE sql SET search_path = '' AS $$
  SELECT * FROM pgmq.read(queue_name := queue_name, vt := sleep_seconds, qty := n, conditional := '{}'::jsonb);
$$;

CREATE OR REPLACE FUNCTION queues.pop(queue_name text)
RETURNS SETOF pgmq.message_record LANGUAGE sql SET search_path = '' AS $$
  SELECT * FROM pgmq.pop(queue_name := queue_name);
$$;

CREATE OR REPLACE FUNCTION queues.archive(queue_name text, message_id bigint)
RETURNS boolean LANGUAGE sql SET search_path = '' AS $$
  SELECT pgmq.archive(queue_name := queue_name, msg_id := message_id);
$$;

CREATE OR REPLACE FUNCTION queues.delete(queue_name text, message_id bigint)
RETURNS boolean LANGUAGE sql SET search_path = '' AS $$
  SELECT pgmq.delete(queue_name := queue_name, msg_id := message_id);
$$;

REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA queues FROM PUBLIC, anon, authenticated, viewer;
REVOKE USAGE ON SCHEMA pgmq FROM anon, authenticated;

GRANT USAGE ON SCHEMA queues, pgmq TO editor, service_role;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA queues TO editor, service_role;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA pgmq TO editor, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA pgmq TO editor, service_role;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA pgmq TO editor, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA pgmq GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO editor, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA pgmq GRANT USAGE, SELECT ON SEQUENCES TO editor, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA pgmq GRANT EXECUTE ON FUNCTIONS TO editor, service_role;

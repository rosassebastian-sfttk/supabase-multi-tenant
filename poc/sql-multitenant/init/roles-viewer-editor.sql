-- Safe on new and already-initialized Project databases. Run it BEFORE the fixture
-- SQL so policies can name the roles; grants on existing objects are repeated here
-- and objects created later get them from the default privileges below.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'viewer') THEN
    CREATE ROLE viewer NOLOGIN NOINHERIT NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'editor') THEN
    CREATE ROLE editor NOLOGIN NOINHERIT NOBYPASSRLS;
  END IF;
END
$$;
-- Never inherit write grants from `authenticated`.
ALTER ROLE viewer NOINHERIT;
ALTER ROLE editor NOINHERIT;
DO $$
BEGIN
  IF pg_has_role('viewer', 'authenticated', 'member') OR pg_has_role('editor', 'authenticated', 'member') THEN
    REVOKE authenticated FROM viewer, editor;
  END IF;
END
$$;
GRANT viewer, editor TO authenticator;

-- Schemas the fixtures and GraphQL need.
GRANT USAGE ON SCHEMA public, graphql_public, graphql, extensions TO viewer, editor;

-- Tables: viewer reads, editor reads and writes. Strip stale write grants from viewer first
-- so a re-run on an already-initialized database converges.
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA public FROM viewer;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO viewer, editor;
GRANT INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO editor;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO editor;

REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO editor;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA graphql_public TO viewer, editor;

ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT SELECT ON TABLES TO viewer, editor;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT INSERT, UPDATE, DELETE ON TABLES TO editor;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO editor;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO editor;

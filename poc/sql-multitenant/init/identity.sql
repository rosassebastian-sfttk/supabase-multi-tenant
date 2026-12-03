CREATE SCHEMA IF NOT EXISTS auth;
CREATE SCHEMA IF NOT EXISTS identity;

-- No foreign key to auth.users: GoTrue owns that table and its migrations.
CREATE TABLE IF NOT EXISTS identity.memberships (
  member_id uuid NOT NULL,
  project text NOT NULL,
  role text NOT NULL CONSTRAINT memberships_role_check CHECK (role IN ('viewer', 'editor')),
  PRIMARY KEY (member_id, project)
);
SELECT 'CREATE ROLE token_exchange LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'token_exchange') \gexec
SELECT format('ALTER ROLE token_exchange PASSWORD %L', :'exchange_password') \gexec

GRANT USAGE ON SCHEMA identity TO token_exchange;
REVOKE ALL ON identity.memberships FROM token_exchange;
GRANT SELECT ON identity.memberships TO token_exchange;

DO $$
BEGIN
  IF to_regclass('auth.users') IS NOT NULL THEN
    GRANT USAGE ON SCHEMA auth TO token_exchange;
    REVOKE ALL ON auth.users FROM token_exchange;
    GRANT SELECT (id, banned_until, deleted_at) ON auth.users TO token_exchange;
    -- auth.users has RLS on; without a policy the role would see no rows.
    DROP POLICY IF EXISTS token_exchange_status ON auth.users;
    CREATE POLICY token_exchange_status ON auth.users FOR SELECT TO token_exchange USING (true);
  END IF;
END $$;

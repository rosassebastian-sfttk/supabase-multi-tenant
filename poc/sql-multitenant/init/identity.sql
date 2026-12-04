CREATE SCHEMA IF NOT EXISTS auth;
CREATE SCHEMA IF NOT EXISTS identity;

SELECT 'CREATE ROLE auth_identity LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'auth_identity') \gexec
SELECT format('ALTER ROLE auth_identity PASSWORD %L', :'identity_password') \gexec

ALTER SCHEMA auth OWNER TO auth_identity;
DO $$
DECLARE o record;
BEGIN
  FOR o IN
    SELECT format('ALTER %s %s OWNER TO auth_identity',
                  CASE c.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW'
                                 WHEN 'm' THEN 'MATERIALIZED VIEW' ELSE 'TABLE' END,
                  c.oid::regclass) AS stmt
    FROM pg_class c WHERE c.relnamespace = 'auth'::regnamespace AND c.relkind IN ('r','p','v','m','S')
      AND c.relowner <> 'auth_identity'::regrole
      AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype IN ('a','i'))
    UNION ALL
    SELECT format('ALTER %s %s OWNER TO auth_identity',
                  CASE p.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END,
                  p.oid::regprocedure)
    FROM pg_proc p WHERE p.pronamespace = 'auth'::regnamespace AND p.proowner <> 'auth_identity'::regrole
    UNION ALL
    SELECT format('ALTER TYPE %s OWNER TO auth_identity', t.oid::regtype)
    FROM pg_type t WHERE t.typnamespace = 'auth'::regnamespace AND t.typtype IN ('e','d')
      AND t.typowner <> 'auth_identity'::regrole
  LOOP
    EXECUTE o.stmt;
  END LOOP;
END $$;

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

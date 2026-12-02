CREATE SCHEMA IF NOT EXISTS auth;
CREATE SCHEMA IF NOT EXISTS identity;

-- No foreign key to auth.users: GoTrue owns that table and its migrations.
CREATE TABLE IF NOT EXISTS identity.memberships (
  member_id uuid NOT NULL,
  project text NOT NULL,
  role text NOT NULL CHECK (role IN ('viewer', 'editor')),
  PRIMARY KEY (member_id, project)
);

# Seeds a cron job, a queue (one queued + one archived message) and a user row in each
# given Postgres service, runs `full-stack.sh up`, and fails if any of it changed.
set -euo pipefail
cd "$(dirname "$0")/.."

services=("$@")
[ ${#services[@]} -gt 0 ] || services=(postgres-a postgres-b)

compose() {
  docker compose --project-name supabase-multitenant-dev --env-file .env.dev \
    --file compose.yaml --file compose.full.yaml --file .projects/compose.generated.json "$@"
}
psql_in() { compose exec -T "$1" psql -U postgres -d postgres -X -At -v ON_ERROR_STOP=1 -c "$2"; }

seed() {
  # Every statement is safe to repeat: schedule() upserts by name, create() is a no-op if the queue exists.
  psql_in "$1" "
    CREATE TABLE IF NOT EXISTS public.upgrade_probe (note text);
    INSERT INTO public.upgrade_probe SELECT 'kept' WHERE NOT EXISTS (SELECT 1 FROM public.upgrade_probe);
    SELECT cron.schedule('upgrade-probe', '0 3 * * *', 'SELECT 1');
    SELECT pgmq.create('upgrade_probe');
    DO \$\$ BEGIN
      IF NOT EXISTS (SELECT 1 FROM pgmq.q_upgrade_probe) AND NOT EXISTS (SELECT 1 FROM pgmq.a_upgrade_probe) THEN
        PERFORM pgmq.send('upgrade_probe', '{\"n\":1}');
        PERFORM pgmq.send('upgrade_probe', '{\"n\":2}');
        PERFORM pgmq.archive('upgrade_probe', (SELECT min(msg_id) FROM pgmq.q_upgrade_probe));
      END IF;
    END \$\$;" >/dev/null
}

snapshot() {
  psql_in "$1" "
    SELECT 'job', jobid, jobname, schedule, command, active FROM cron.job ORDER BY jobid;
    SELECT 'queued', msg_id, message FROM pgmq.q_upgrade_probe ORDER BY msg_id;
    SELECT 'archived', msg_id, message FROM pgmq.a_upgrade_probe ORDER BY msg_id;
    SELECT 'row', note FROM public.upgrade_probe;
    SELECT 'schema', r, has_schema_privilege(r, s, 'usage')
      FROM unnest(ARRAY['anon','authenticated','viewer','editor','service_role']) r, unnest(ARRAY['pgmq','queues','cron']) s ORDER BY 2, 3;
    SELECT 'fn', grantee, routine_name FROM information_schema.routine_privileges
      WHERE routine_schema = 'queues' AND grantee IN ('anon','authenticated','viewer','editor','service_role','PUBLIC') ORDER BY 2, 3;"
}

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

for service in "${services[@]}"; do seed "$service"; snapshot "$service" >"$tmp/$service.before"; done
scripts/full-stack.sh up >"$tmp/up.log" 2>&1 || { tail -40 "$tmp/up.log" >&2; echo "FAIL: full-stack.sh up" >&2; exit 1; }

status=0
for service in "${services[@]}"; do
  snapshot "$service" >"$tmp/$service.after"
  if diff -u "$tmp/$service.before" "$tmp/$service.after"; then
    echo "PASS: $service unchanged after repeating up ($(wc -l <"$tmp/$service.after" | tr -d ' ') rows compared)"
  else
    echo "FAIL: $service changed after repeating up" >&2
    status=1
  fi
done

for service in "${services[@]}"; do
  psql_in "$service" "SELECT cron.unschedule('upgrade-probe'); SELECT pgmq.drop_queue('upgrade_probe'); DROP TABLE public.upgrade_probe;" >/dev/null || true
done
exit "$status"

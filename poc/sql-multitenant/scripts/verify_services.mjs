#!/usr/bin/env node
import { execFileSync } from 'node:child_process'
import { createHmac, randomBytes, randomUUID } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { createClient } from '@supabase/supabase-js'

const projectDir = resolve(import.meta.dirname, '..')
const rolesSql = await readFile(resolve(projectDir, 'init/roles-viewer-editor.sql'), 'utf8')
const env = parseEnv(await readFile(resolve(projectDir, '.env.dev'), 'utf8'))
const phase = process.argv.includes('--phase')
  ? process.argv[process.argv.indexOf('--phase') + 1]
  : 'all'

function parseEnv(source) {
  return Object.fromEntries(
    source
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter((line) => line && !line.startsWith('#'))
      .map((line) => {
        const separator = line.indexOf('=')
        return separator < 0 ? null : [line.slice(0, separator), line.slice(separator + 1)]
      })
      .filter(Boolean)
  )
}

function assert(condition, message) {
  if (!condition) throw new Error(message)
}

function pass(message) {
  console.log(`PASS: ${message}`)
}

function project(suffix) {
  const id = suffix === 'A' ? 'poc-a' : 'poc-b'
  return {
    id,
    base: `http://${id}.localhost:${env.API_GW_PORT}`,
    anonKey: env[`TENANT_${suffix}_ANON_KEY`],
    serviceKey: env[`TENANT_${suffix}_SERVICE_ROLE_KEY`],
    jwtSecret: env[`TENANT_${suffix}_JWT_SECRET`],
    authService: `auth-${suffix.toLowerCase()}`,
    marker: suffix === 'A' ? 'PROJECT_A_ONLY' : 'PROJECT_B_ONLY',
    label: suffix,
    authAdminPort: env[`AUTH_${suffix}_ADMIN_PORT`] ?? (suffix === 'A' ? '18031' : '18032'),
  }
}

const A = project('A')
const B = project('B')
const clients = new Set()
const channels = []
const temporaryBuckets = []
const temporaryObjects = []
const services = new Map()
const userClients = new Map()

function clientFor(tenant, key = tenant.anonKey) {
  const client = createClient(tenant.base, key, {
    auth: {
      autoRefreshToken: false,
      persistSession: false,
      detectSessionInUrl: false,
    },
    realtime: { params: { eventsPerSecond: 50 } },
  })
  clients.add(client)
  return client
}

function adminFor(tenant) {
  if (!services.has(tenant.id)) services.set(tenant.id, clientFor(tenant, tenant.serviceKey))
  return services.get(tenant.id)
}

async function responseJson(url, init = {}) {
  const response = await fetch(url, init)
  const text = await response.text()
  let body = null
  try {
    body = text ? JSON.parse(text) : null
  } catch {
    body = text
  }
  return { response, body }
}

async function assertIdentityRows() {
  for (const tenant of [A, B]) {
    const client = clientFor(tenant)
    const { data, error } = await client.from('tenant_probe').select('project_id,marker')
    assert(!error, `${tenant.id} REST query failed: ${error?.message}`)
    assert(data?.length === 1, `${tenant.id} REST returned an unexpected row count`)
    assert(
      data[0].project_id === tenant.id && data[0].marker === tenant.marker,
      `${tenant.id} REST returned another project's marker`
    )

    const { data: nearest, error: vectorError } = await client.rpc('nearest_vector_probe', {
      query_embedding: tenant.id === A.id ? '[1,0,0]' : '[0,1,0]',
    })
    assert(!vectorError, `${tenant.id} pgvector RPC failed: ${vectorError?.message}`)
    assert(
      nearest?.length === 1 && nearest[0].project_id === tenant.id,
      `${tenant.id} pgvector search returned another project`
    )
  }
  pass(
    'A and B REST queries and pgvector nearest-neighbor RPC return only their own database markers'
  )

  for (const tenant of [A, B]) {
    const { response, body } = await responseJson(`${tenant.base}/graphql/v1`, {
      method: 'POST',
      headers: {
        apikey: tenant.anonKey,
        authorization: `Bearer ${tenant.anonKey}`,
        'content-type': 'application/json',
      },
      body: JSON.stringify({
        query:
          'query { tenant_probeCollection(first: 5) { edges { node { project_id marker } } } }',
      }),
    })
    const graphText = JSON.stringify(body)
    assert(
      response.ok && graphText.includes(tenant.marker),
      `${tenant.id} GraphQL query failed or returned the wrong project marker`
    )
    assert(
      !graphText.includes(tenant.id === A.id ? B.marker : A.marker),
      `${tenant.id} GraphQL response exposed another project marker`
    )
  }
  pass('GraphQL is enabled and returns the isolated A/B schema through the gateway')
}

// Runs SQL as the Project admin through the internal network (not through the gateway).
function adminSql(tenant, sql, user = 'postgres') {
  const suffix = tenant.label.toLowerCase()
  return execFileSync(
    'docker',
    [
      'compose',
      '--project-name',
      'supabase-multitenant-dev',
      '--env-file',
      '.env.dev',
      '--file',
      'compose.yaml',
      '--file',
      'compose.full.yaml',
      'exec',
      '-T',
      `postgres-${suffix}`,
      'psql',
      '-U',
      user,
      '-d',
      env[`TENANT_${tenant.label}_DB_NAME`] ?? 'postgres',
      '-X',
      '-At',
      '--set=ON_ERROR_STOP=1',
    ],
    { cwd: projectDir, encoding: 'utf8', input: sql }
  )
}

function graphql(tenant, token, query) {
  return responseJson(`${tenant.base}/graphql/v1`, {
    method: 'POST',
    headers: {
      apikey: tenant.anonKey,
      authorization: `Bearer ${token}`,
      'content-type': 'application/json',
    },
    body: JSON.stringify({ query }),
  })
}

// Reaches a Project GoTrue on the internal network only (not through the gateway).
function internalAuth(tenant, path, headers = []) {
  const args = [
    'compose',
    '--project-name',
    'supabase-multitenant-dev',
    '--env-file',
    '.env.dev',
    '--file',
    'compose.yaml',
    '--file',
    'compose.full.yaml',
    'exec',
    '-T',
    tenant.authService,
    'wget',
    '-qO-',
    ...headers.flatMap((h) => ['--header', h]),
    `http://127.0.0.1:9999${path}`,
  ]
  return JSON.parse(execFileSync('docker', args, { cwd: projectDir, encoding: 'utf8' }))
}

async function verifyProjectAdminPathsClosed() {
  for (const tenant of [A, B]) {
    for (const path of ['/auth/v1/signup', '/auth/v1/admin/users', '/auth/v1/health']) {
      const response = await fetch(`${tenant.base}${path}`, {
        method: 'POST',
        headers: { apikey: tenant.anonKey },
      })
      assert(
        response.status === 404,
        `${tenant.id} gateway served ${path} (status ${response.status})`
      )
    }
    assert(
      internalAuth(tenant, '/settings').disable_signup === true,
      `${tenant.id} GoTrue signup is not disabled`
    )
    const admin = internalAuth(tenant, '/admin/users?per_page=1', [
      `Authorization: Bearer ${tenant.serviceKey}`,
    ])
    assert(Array.isArray(admin.users), `${tenant.id} internal admin API did not answer`)
  }
  pass(
    'Project signup is disabled, signup/admin/health return 404 on Project hosts, and internal GoTrue admin still works'
  )
}

function authAdmin(tenant, method, path, payload) {
  return responseJson(`http://127.0.0.1:${tenant.authAdminPort}${path}`, {
    method,
    headers: { authorization: `Bearer ${tenant.serviceKey}`, 'content-type': 'application/json' },
    body: payload ? JSON.stringify(payload) : undefined,
  })
}

const testUsers = []
async function createUser(tenant, { email = `user-${randomUUID()}@example.test`, role } = {}) {
  const password = randomBytes(12).toString('hex')
  const { response, body } = await authAdmin(tenant, 'POST', '/admin/users', {
    email,
    password,
    role,
    email_confirm: true,
  })
  assert(response.ok, `${tenant.id} admin could not create a User (status ${response.status})`)
  testUsers.push({ tenant, id: body.id })
  return { id: body.id, email, password }
}

const claimsOf = (token) => JSON.parse(Buffer.from(token.split('.')[1], 'base64url'))

async function signIn(tenant, { email, password }) {
  const client = clientFor(tenant)
  const { data, error } = await client.auth.signInWithPassword({ email, password })
  assert(!error, `${tenant.id} password sign-in failed: ${error?.message}`)
  return { client, session: data.session, claims: claimsOf(data.session.access_token) }
}

async function userFor(tenant, role = 'editor') {
  const created = await createUser(tenant, { role })
  const { client, session } = await signIn(tenant, created)
  const user = { client, user: { id: created.id }, token: session.access_token }
  if (role === 'editor') userClients.set(tenant.id, user)
  return user
}

async function verifyProjectLogin() {
  // The Role given at creation reaches the token; without one the User is a viewer.
  for (const tenant of [A, B]) {
    for (const [given, expected] of [
      ['editor', 'editor'],
      ['viewer', 'viewer'],
      [undefined, 'viewer'],
    ]) {
      const user = await createUser(tenant, { role: given })
      const { client, session, claims } = await signIn(tenant, user)
      assert(
        claims.role === expected && claims.sub === user.id,
        `${tenant.id} User created with role ${given} got a token with role ${claims.role}`
      )
      assert(
        claims.exp - claims.iat === 300,
        `${tenant.id} token lasts ${claims.exp - claims.iat}s`
      )
      assert(session.refresh_token, `${tenant.id} sign-in returned no refresh token`)

      const current = await client.auth.getUser()
      assert(
        !current.error && current.data.user.id === user.id,
        `${tenant.id} current-user failed: ${current.error?.message}`
      )

      const updateSelf = (payload) =>
        responseJson(`${tenant.base}/auth/v1/user`, {
          method: 'PUT',
          headers: {
            apikey: tenant.anonKey,
            authorization: `Bearer ${session.access_token}`,
            'content-type': 'application/json',
          },
          body: JSON.stringify(payload),
        })
      const wanted = expected === 'viewer' ? 'editor' : 'viewer'
      const roleUpdate = await updateSelf({ role: wanted })
      assert(
        roleUpdate.response.status === 200,
        `${tenant.id} self-update answered ${roleUpdate.response.status}`
      )
      const metadataUpdate = await updateSelf({ app_metadata: { role: wanted } })
      assert(
        [200, 403].includes(metadataUpdate.response.status),
        `${tenant.id} app_metadata self-update answered ${metadataUpdate.response.status}`
      )
      const refreshed = await client.auth.refreshSession()
      assert(!refreshed.error, `${tenant.id} refresh failed: ${refreshed.error?.message}`)
      assert(
        claimsOf(refreshed.data.session.access_token).role === expected,
        `${tenant.id} a User changed their own Role`
      )

      const { error: signOutError } = await client.auth.signOut()
      assert(!signOutError, `${tenant.id} sign-out failed: ${signOutError?.message}`)
      const after = await clientFor(tenant).auth.refreshSession({
        refresh_token: refreshed.data.session.refresh_token,
      })
      assert(
        after.error?.status === 400,
        `${tenant.id} refresh after sign-out was not refused: ${after.error?.status ?? 'accepted'}`
      )
    }
  }

  // The same email is two Users with separate passwords.
  const email = `user-${randomUUID()}@example.test`
  const inA = await createUser(A, { email })
  const inB = await createUser(B, { email })
  assert(inA.id !== inB.id, 'the same email got one User ID in both Projects')
  for (const [tenant, own, foreign] of [
    [A, inA, inB],
    [B, inB, inA],
  ]) {
    await signIn(tenant, own)
    const { error } = await clientFor(tenant).auth.signInWithPassword({
      email,
      password: foreign.password,
    })
    assert(error?.status === 400, `${tenant.id} did not refuse the other Project's password`)
  }

  const legacy = await createUser(A, { role: 'authenticated' })
  const before = await signIn(A, legacy)
  assert(before.claims.role === 'authenticated', 'the legacy user was not created as authenticated')
  execFileSync('python3', ['scripts/prepare_test_fixtures.py'], {
    cwd: projectDir,
    env: { ...process.env, POC_STACK: 'full' },
    stdio: 'pipe',
  })
  const converted = await signIn(A, legacy)
  assert(
    converted.claims.role === 'viewer' && converted.claims.sub === legacy.id,
    `an authenticated user was not converted to viewer (role ${converted.claims.role})`
  )
  pass(
    'Project login: Role in the token (default viewer, not self-editable), 5-minute tokens, same email is two Users, setup converts authenticated to viewer'
  )
}

const getAs = (tenant, path, token) =>
  responseJson(`${tenant.base}${path}`, {
    headers: { apikey: tenant.anonKey, authorization: `Bearer ${token}` },
  })

const joinRealtime = async (tenant, token) => {
  const client = clientWithToken(tenant, token)
  // Without this the join can leave before the token resolves and carry only the anon key.
  await client.realtime.setAuth(token)
  const channel = client.channel(`isolation-${randomUUID()}`)
  channels.push(channel)
  return subscribe(channel, tenant.id)
}

async function verifyProjectIsolation() {
  const bucket = `poc-isolation-${randomBytes(5).toString('hex')}`
  const path = 'own.txt'
  const sessions = new Map()
  for (const tenant of [A, B]) {
    sessions.set(
      tenant,
      (await signIn(tenant, await createUser(tenant, { role: 'editor' }))).session
    )
    await ensureBucket(adminFor(tenant), bucket, false)
    temporaryBuckets.push({ tenant, name: bucket })
    // Each User uploads their own object, under the same name in both Projects.
    const own = clientWithToken(tenant, sessions.get(tenant).access_token)
    await upload(own, tenant, bucket, path, tenant.marker)
    temporaryObjects.push({ tenant, bucket, path })
  }

  const query = 'query { tenant_probeCollection(first: 5) { edges { node { marker } } } }'
  for (const [tenant, other] of [
    [A, B],
    [B, A],
  ]) {
    const { access_token: token, refresh_token } = sessions.get(tenant)

    for (const [service, call, refused] of [
      ['Auth', (t) => getAs(t, '/auth/v1/user', token), [401, 403]],
      ['REST', (t) => getAs(t, '/rest/v1/tenant_probe?select=marker', token), [401]],
      ['GraphQL', (t) => graphql(t, token, query), [401]],
      ['Edge Functions', (t) => getAs(t, '/functions/v1/tenant-probe', token), [401]],
    ]) {
      const own = await call(tenant)
      assert(
        own.response.status === 200 && !own.body?.errors,
        `${tenant.id} ${service} refused its own token (status ${own.response.status})`
      )
      const crossed = await call(other)
      assert(
        refused.includes(crossed.response.status),
        `${other.id} ${service} did not refuse a ${tenant.id} token (status ${crossed.response.status})`
      )
    }

    const stored = await readObject(clientWithToken(tenant, token), tenant, bucket, path)
    assert(stored.toString() === tenant.marker, `${tenant.id} Storage returned the wrong object`)
    const crossedObject = await getAs(other, `/storage/v1/object/${bucket}/${path}`, token)
    assert(
      !crossedObject.response.ok,
      `${other.id} Storage served an object to a ${tenant.id} token`
    )
    assert(
      (await getAs(tenant, '/storage/v1/bucket', token)).response.ok,
      `${tenant.id} Storage refused its own token`
    )
    const crossedList = await getAs(other, '/storage/v1/bucket', token)
    assert(
      !crossedList.response.ok && /signature/i.test(JSON.stringify(crossedList.body)),
      `${other.id} Storage did not reject a ${tenant.id} token (status ${crossedList.response.status})`
    )

    await joinRealtime(tenant, token)
    const joined = await joinRealtime(other, token).then(
      () => 'SUBSCRIBED',
      (error) => error.message
    )
    assert(
      joined.includes('CHANNEL_ERROR'),
      `${other.id} Realtime did not refuse a ${tenant.id} token: ${joined}`
    )

    const crossedRefresh = await clientFor(other).auth.refreshSession({ refresh_token })
    assert(
      crossedRefresh.error?.status === 400,
      `${other.id} did not refuse a ${tenant.id} refresh token`
    )
    const refreshed = await clientFor(tenant).auth.refreshSession({ refresh_token })
    assert(!refreshed.error, `${tenant.id} refused its own refresh token`)

    for (const [target, expected] of [
      [tenant, 200],
      [other, 401],
    ]) {
      // Sent as a client would: the same key in both headers.
      const { response } = await responseJson(`${target.base}/rest/v1/tenant_probe?select=marker`, {
        headers: { apikey: tenant.anonKey, authorization: `Bearer ${tenant.anonKey}` },
      })
      assert(
        response.status === expected,
        `${target.id} REST answered ${response.status} to the ${tenant.id} anon key`
      )
    }

    const now = Math.floor(Date.now() / 1000)
    for (const [exp, expected] of [
      [now + 300, [200]],
      [now - 60, [401, 403]],
    ]) {
      const signed = signHs256(tenant.jwtSecret, { ...claimsOf(token), iat: exp - 300, exp })
      for (const url of ['/rest/v1/tenant_probe?select=marker', '/auth/v1/user']) {
        const { response } = await getAs(tenant, url, signed)
        assert(
          expected.includes(response.status),
          `${tenant.id} ${url} answered ${response.status} to a token with exp ${exp - now}s`
        )
      }
    }
  }
  pass(
    "A and B refuse each other's access tokens (Auth, REST, GraphQL, Storage, Realtime, Edge Functions), refresh tokens and anon keys; REST and Auth refuse expired tokens"
  )
}

async function verifyAccessChanges() {
  for (const tenant of [A, B]) {
    const user = await createUser(tenant, { role: 'viewer' })
    const doomed = await createUser(tenant)
    const { client } = await signIn(tenant, user)
    const { client: doomedClient } = await signIn(tenant, doomed)
    const change = async (method, id, payload) => {
      const { response } = await authAdmin(tenant, method, `/admin/users/${id}`, payload)
      assert(response.ok, `${tenant.id} admin ${method} failed (status ${response.status})`)
    }

    for (const role of ['editor', 'viewer']) {
      await change('PUT', user.id, { role })
      const { data, error } = await client.auth.refreshSession()
      assert(!error, `${tenant.id} refresh failed: ${error?.message}`)
      assert(
        claimsOf(data.session.access_token).role === role,
        `${tenant.id} refresh did not return the new Role ${role}`
      )
    }

    await change('PUT', user.id, { ban_duration: '1h' })
    const banned = await client.auth.refreshSession()
    assert(banned.error?.status === 400, `${tenant.id} a banned User could refresh`)

    const before = await doomedClient.auth.refreshSession()
    assert(!before.error, `${tenant.id} refresh before deletion failed: ${before.error?.message}`)
    await change('DELETE', doomed.id)
    testUsers.splice(
      testUsers.findIndex((entry) => entry.id === doomed.id),
      1
    )
    const deleted = await doomedClient.auth.refreshSession()
    assert(deleted.error?.status === 400, `${tenant.id} a deleted User could refresh`)
  }
  pass('A Role change applies at the next refresh, and banned or deleted Users cannot refresh')
}

async function verifyAuthAndRls() {
  const a = await userFor(A)
  const b = await userFor(B)

  for (const [tenant, account] of [
    [A, a],
    [B, b],
  ]) {
    const { data, error } = await account.client
      .from('tenant_owned_records')
      .insert({ owner_id: account.user.id, project_id: tenant.id, payload: `owner-${tenant.id}` })
      .select('id,project_id,payload')
      .single()
    assert(!error, `${tenant.id} owner-scoped insert failed: ${error?.message}`)
    assert(
      data?.project_id === tenant.id && data?.payload === `owner-${tenant.id}`,
      `${tenant.id} owner-scoped insert returned unexpected data`
    )

    const { data: ownRows, error: selectError } = await account.client
      .from('tenant_owned_records')
      .select('id,owner_id,payload')
    assert(
      !selectError && ownRows?.some((row) => row.owner_id === account.user.id),
      `${tenant.id} user could not read its own row`
    )

    const { error: forgedOwnerError } = await account.client
      .from('tenant_owned_records')
      .insert({ owner_id: randomUUID(), project_id: tenant.id, payload: 'forged-owner' })
    assert(forgedOwnerError, `${tenant.id} RLS accepted an insert for a different owner`)
  }

  const crossRest = await fetch(`${B.base}/rest/v1/tenant_probe?select=project_id,marker`, {
    headers: { apikey: B.anonKey, authorization: `Bearer ${a.token}` },
  })
  assert(crossRest.status === 401, 'Project B REST accepted a user JWT signed by project A')
  pass('owner RLS and cross-Project REST token rejection are isolated A/B')
}

// A GRANT failure says "permission denied"; an RLS failure says "row-level security".
// Both are SQLSTATE 42501, so only the message tells the two apart.
const isGrantFailure = (error) => error?.code === '42501' && /permission denied/.test(error.message)
const isRlsFailure = (error) => error?.code === '42501' && /row-level security/.test(error.message)

async function verifyViewerAndEditor() {
  for (const tenant of [A, B]) {
    const viewer = await userFor(tenant, 'viewer')
    const editor = await userFor(tenant)

    // viewer reads through REST, GraphQL and a read function
    const { data: rows, error: readError } = await viewer.client
      .from('tenant_probe')
      .select('project_id,marker')
    assert(
      !readError && rows?.length === 1 && rows[0].marker === tenant.marker,
      `${tenant.id} viewer could not read through REST: ${readError?.message}`
    )
    const gql = await graphql(
      tenant,
      viewer.token,
      'query { tenant_probeCollection(first: 5) { edges { node { marker } } } }'
    )
    assert(
      gql.response.ok && JSON.stringify(gql.body).includes(tenant.marker) && !gql.body?.errors,
      `${tenant.id} viewer GraphQL read failed: ${JSON.stringify(gql.body)}`
    )
    const { data: nearest, error: rpcError } = await viewer.client.rpc('nearest_vector_probe', {
      query_embedding: '[1,0,0]',
    })
    assert(
      !rpcError && nearest?.[0]?.project_id === tenant.id,
      `${tenant.id} viewer read RPC failed: ${rpcError?.message}`
    )

    // viewer writes are refused by a missing GRANT, not by RLS
    const row = { owner_id: viewer.user.id, project_id: tenant.id, payload: 'viewer-write' }
    const { error: viewerInsert } = await viewer.client.from('tenant_owned_records').insert(row)
    assert(
      isGrantFailure(viewerInsert),
      `${tenant.id} viewer insert was not refused by a GRANT: ${viewerInsert?.message}`
    )
    const { error: viewerUpdate } = await viewer.client
      .from('tenant_probe')
      .update({ marker: 'x' })
      .eq('project_id', tenant.id)
    assert(
      isGrantFailure(viewerUpdate),
      `${tenant.id} viewer update was not refused by a GRANT: ${viewerUpdate?.message}`
    )
    const insertMutation = (owner) =>
      `mutation { insertIntotenant_owned_recordsCollection(objects: [{owner_id: "${owner}", project_id: "${tenant.id}", payload: "gql"}]) { affectedCount } }`
    const mutation = await graphql(tenant, viewer.token, insertMutation(viewer.user.id))
    assert(mutation.body?.errors?.length, `${tenant.id} viewer GraphQL mutation was accepted`)
    // Positive control: the same mutation works for an editor, so the viewer error is the role, not a typo.
    const editorMutation = await graphql(tenant, editor.token, insertMutation(editor.user.id))
    assert(
      !editorMutation.body?.errors &&
        editorMutation.body?.data?.insertIntotenant_owned_recordsCollection?.affectedCount === 1,
      `${tenant.id} editor GraphQL mutation failed: ${JSON.stringify(editorMutation.body)}`
    )

    // editor writes; with the same GRANTs, a forged owner is refused by RLS
    const ownRow = { ...row, owner_id: editor.user.id }
    const { error: editorInsert } = await editor.client.from('tenant_owned_records').insert(ownRow)
    assert(!editorInsert, `${tenant.id} editor insert failed: ${editorInsert?.message}`)
    const { error: forged } = await editor.client
      .from('tenant_owned_records')
      .insert({ ...ownRow, owner_id: randomUUID() })
    assert(
      isRlsFailure(forged),
      `${tenant.id} editor forged owner was not refused by RLS: ${forged?.message}`
    )

    // roles are separate and do not inherit write grants from authenticated
    const membership = adminSql(
      tenant,
      `SELECT rolname || ':' || rolinherit FROM pg_roles WHERE rolname IN ('viewer','editor') ORDER BY 1;
       SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member WHERE r.rolname IN ('viewer','editor') AND m.roleid = 'authenticated'::regrole;
       SELECT has_table_privilege('viewer','public.tenant_owned_records','INSERT');`
    )
    assert(
      membership.trim() === 'editor:false\nviewer:false\n0\nf',
      `${tenant.id} viewer/editor role setup is wrong: ${membership}`
    )

    // running the setup script again changes nothing
    const aclSnapshot = () =>
      adminSql(
        tenant,
        `SELECT md5(string_agg(x, '|' ORDER BY x)) FROM (
      SELECT 'c:' || oid::regclass || coalesce(relacl::text, '') AS x FROM pg_class WHERE relnamespace IN ('public'::regnamespace, 'graphql_public'::regnamespace, 'graphql'::regnamespace) AND relkind IN ('r','S','v')
      UNION ALL SELECT 'p:' || oid::regprocedure || coalesce(proacl::text, '') FROM pg_proc WHERE pronamespace IN ('public'::regnamespace, 'graphql_public'::regnamespace, 'graphql'::regnamespace)
      UNION ALL SELECT 'n:' || nspname || coalesce(nspacl::text, '') FROM pg_namespace
      UNION ALL SELECT 'd:' || defaclrole::regrole || defaclnamespace::text || defaclobjtype::text || defaclacl::text FROM pg_default_acl
      UNION ALL SELECT 'm:' || roleid::regrole || member::regrole FROM pg_auth_members) t`
      )
    const before = aclSnapshot()
    adminSql(tenant, rolesSql)
    assert(
      aclSnapshot() === before,
      `${tenant.id} running the viewer/editor setup twice changed the database`
    )

    // a viewer that already holds a write grant loses it when the setup runs again
    adminSql(tenant, 'GRANT INSERT ON public.tenant_probe TO viewer;')
    adminSql(tenant, rolesSql)
    assert(
      adminSql(
        tenant,
        "SELECT has_table_privilege('viewer','public.tenant_probe','INSERT')"
      ).trim() === 'f',
      `${tenant.id} setup did not revoke a stale viewer write grant`
    )

    // objects created after setup follow the same rules
    adminSql(
      tenant,
      `
      DROP TABLE IF EXISTS public.late_table; DROP FUNCTION IF EXISTS public.late_write(); DROP FUNCTION IF EXISTS public.late_read();
      CREATE TABLE public.late_table (id int PRIMARY KEY, owner_id uuid);
      ALTER TABLE public.late_table ENABLE ROW LEVEL SECURITY;
      CREATE POLICY late_all ON public.late_table FOR ALL TO viewer, editor USING (true) WITH CHECK (true);
      INSERT INTO public.late_table VALUES (1, NULL);
      CREATE FUNCTION public.late_write() RETURNS void LANGUAGE sql AS $$ INSERT INTO public.late_table VALUES (2, NULL) $$;
      NOTIFY pgrst, 'reload schema';`
    )
    try {
      // PostgREST reloads its schema cache asynchronously after NOTIFY; poll until it sees the table.
      for (let attempt = 0; ; attempt++) {
        const { error } = await viewer.client.from('late_table').select('id').limit(1)
        if (!error || error.code !== 'PGRST205') break
        assert(attempt < 40, `${tenant.id} PostgREST did not pick up the new table in time`)
        await new Promise((resolvePromise) => setTimeout(resolvePromise, 250))
      }
      const { data: lateRows, error: lateReadError } = await viewer.client
        .from('late_table')
        .select('id')
      assert(
        !lateReadError && lateRows?.length === 1,
        `${tenant.id} viewer cannot read a table created after setup: ${lateReadError?.message}`
      )
      const { error: lateInsert } = await viewer.client.from('late_table').insert({ id: 3 })
      assert(
        isGrantFailure(lateInsert),
        `${tenant.id} viewer could write to a table created after setup: ${lateInsert?.message}`
      )
      const { error: lateRpc } = await viewer.client.rpc('late_write')
      assert(
        lateRpc?.code === '42501' && /permission denied for function/.test(lateRpc.message),
        `${tenant.id} viewer could call a writing function created after setup: ${lateRpc?.message}`
      )
      const { error: lateEditorRpc } = await editor.client.rpc('late_write')
      assert(
        !lateEditorRpc,
        `${tenant.id} editor could not call a function created after setup: ${lateEditorRpc?.message}`
      )
    } finally {
      adminSql(
        tenant,
        'DROP TABLE IF EXISTS public.late_table CASCADE; DROP FUNCTION IF EXISTS public.late_write();'
      )
    }
    adminSql(tenant, 'DROP EXTENSION IF EXISTS pg_trgm;')
    try {
      adminSql(tenant, 'CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA extensions;')
      const canCall = (role) =>
        adminSql(
          tenant,
          `SELECT has_function_privilege('${role}', 'extensions.similarity(text,text)', 'EXECUTE')`
        ).trim()
      assert(
        canCall('anon') === 't' && canCall('authenticated') === 't',
        `${tenant.id} an extension installed after setup is not callable by anon or authenticated`
      )
      // A table created by supabase_admin gets no viewer or editor grants, so it fails closed.
      adminSql(
        tenant,
        'DROP TABLE IF EXISTS public.admin_late_table; CREATE TABLE public.admin_late_table (id int);',
        'supabase_admin'
      )
      const privilege = (role, kind) =>
        adminSql(
          tenant,
          `SELECT has_table_privilege('${role}', 'public.admin_late_table', '${kind}')`
        ).trim()
      assert(
        privilege('viewer', 'SELECT') === 'f' && privilege('editor', 'INSERT') === 'f',
        `${tenant.id} a table created by supabase_admin is open to viewer or editor`
      )
    } finally {
      adminSql(tenant, 'DROP TABLE IF EXISTS public.admin_late_table;', 'supabase_admin')
      adminSql(tenant, 'DROP EXTENSION IF EXISTS pg_trgm;')
    }
  }
  pass(
    'viewer reads and cannot write (GRANT vs RLS told apart), editor writes, and later tables/functions follow the same rules in A and B'
  )
}

// An administrator gives an uploaded object to a User (ADR 0005).
function assignObject(tenant, bucket, name, ownerId) {
  const updated = adminSql(
    tenant,
    `UPDATE storage.objects SET owner_id = '${ownerId}' WHERE bucket_id = '${bucket}' AND name = '${name}';`,
    'supabase_admin'
  )
  assert(updated.trim() === 'UPDATE 1', `${tenant.id} could not assign ${name}: ${updated}`)
}

// Records and objects are private to their owner (ADR 0005).
async function verifyOwnership() {
  const bucket = `poc-owner-${randomBytes(5).toString('hex')}`
  for (const tenant of [A, B]) {
    await ensureBucket(adminFor(tenant), bucket, false)
    temporaryBuckets.push({ tenant, name: bucket })
    const owner = await userFor(tenant)
    const intruder = await userFor(tenant)
    const viewer = await userFor(tenant, 'viewer')
    const records = ({ client }) => client.from('tenant_owned_records')
    const row = (user, payload) => ({ owner_id: user.user.id, project_id: tenant.id, payload })

    // records: an editor manages their own
    const { data: record, error: inserted } = await records(owner)
      .insert(row(owner, 'mine'))
      .select('id')
      .single()
    assert(!inserted, `${tenant.id} editor insert failed: ${inserted?.message}`)
    const read = async (user, id) => (await records(user).select('payload').eq('id', id)).data
    const update = (user, id, values) => records(user).update(values).eq('id', id).select('id')
    const remove = (user, id) => records(user).delete().eq('id', id).select('id')
    const updated = await update(owner, record.id, { payload: 'changed' })
    assert(
      updated.data?.length === 1,
      `${tenant.id} editor update failed: ${updated.error?.message}`
    )

    // records: another editor sees and changes nothing
    assert(
      (await read(intruder, record.id))?.length === 0,
      `${tenant.id} record was read by another`
    )
    const theirUpdate = await update(intruder, record.id, { payload: 'stolen' })
    const theirDelete = await remove(intruder, record.id)
    assert(
      theirUpdate.data?.length === 0 && theirDelete.data?.length === 0,
      `${tenant.id} record was changed or deleted by another`
    )
    assert(
      (await read(owner, record.id))?.[0]?.payload === 'changed',
      `${tenant.id} owner's record did not survive`
    )
    for (const [action, { error }] of [
      ['insert for another', await records(intruder).insert(row(owner, 'forged'))],
      ['give away', await update(owner, record.id, { owner_id: intruder.user.id })],
    ]) {
      assert(isRlsFailure(error), `${tenant.id} ${action}: ${error?.message ?? 'was accepted'}`)
    }
    const deleted = await remove(owner, record.id)
    assert(
      deleted.data?.length === 1,
      `${tenant.id} editor delete failed: ${deleted.error?.message}`
    )

    // records: a viewer reads what is theirs and writes nothing
    const assigned = randomUUID()
    adminSql(
      tenant,
      `INSERT INTO public.tenant_owned_records (id, owner_id, project_id, payload) VALUES ('${assigned}', '${viewer.user.id}', '${tenant.id}', 'assigned');`
    )
    for (const [action, { error }] of [
      ['insert', await records(viewer).insert(row(viewer, 'no'))],
      ['update', await update(viewer, assigned, { payload: 'no' })],
      ['delete', await remove(viewer, assigned)],
    ]) {
      assert(
        isGrantFailure(error),
        `${tenant.id} viewer ${action}: ${error?.message ?? 'was accepted'}`
      )
    }
    assert(
      (await read(viewer, assigned))?.[0]?.payload === 'assigned',
      `${tenant.id} viewer could not read their record`
    )
    const { data: theirs } = await records(owner)
      .insert(row(owner, 'not the viewer'))
      .select('id')
      .single()
    assert((await read(owner, theirs.id))?.length === 1, `${tenant.id} owner lost their record`)
    assert(
      (await read(viewer, theirs.id))?.length === 0,
      `${tenant.id} viewer read another's record`
    )
    const authenticatedHasAccess = adminSql(
      tenant,
      `SELECT has_table_privilege('authenticated', 'public.tenant_owned_records', 'SELECT, INSERT, UPDATE, DELETE');`
    )
    assert(
      authenticatedHasAccess.trim() === 'f',
      `${tenant.id} authenticated can reach the owned records`
    )

    // objects: an editor manages their own
    const objects = ({ client }) => client.storage.from(bucket)
    const path = 'owned.txt'
    await upload(owner.client, tenant, bucket, path, 'mine')
    temporaryObjects.push({ tenant, bucket, path })
    const replaced = await objects(owner).update(path, 'changed')
    assert(!replaced.error, `${tenant.id} editor replace failed: ${replaced.error?.message}`)

    // objects: another editor sees and changes nothing
    for (const [action, { error }] of [
      ['read', await objects(intruder).download(path)],
      ['replace', await objects(intruder).update(path, 'stolen')],
      ['upsert', await objects(intruder).upload(path, 'stolen', { upsert: true })],
    ]) {
      assert(error, `${tenant.id} another editor could ${action} an object`)
    }
    const theirRemove = await objects(intruder).remove([path])
    assert(!theirRemove.data?.length, `${tenant.id} another editor deleted an object`)
    assert(
      (await readObject(owner.client, tenant, bucket, path)).toString() === 'changed',
      `${tenant.id} owner's object did not survive`
    )

    // the Storage API sets the owner itself, so forged owners are checked at the database
    const asOwner = (sql) =>
      adminSql(
        tenant,
        `BEGIN; SET LOCAL ROLE editor; SET LOCAL "request.jwt.claims" = '{"sub":"${owner.user.id}","role":"editor"}'; ${sql}; ROLLBACK;`,
        'supabase_admin'
      )
    const insertAs = (id) =>
      `INSERT INTO storage.objects (bucket_id, name, owner_id) VALUES ('${bucket}', 'forged.txt', '${id}')`
    asOwner(insertAs(owner.user.id)) // positive control
    for (const sql of [
      insertAs(intruder.user.id),
      `UPDATE storage.objects SET owner_id = '${intruder.user.id}' WHERE bucket_id = '${bucket}' AND name = '${path}'`,
    ]) {
      let refusal = ''
      try {
        asOwner(sql)
      } catch (error) {
        refusal = error.stderr
      }
      assert(/row-level security/.test(refusal), `${tenant.id} database accepted: ${sql}`)
    }
    const removed = await objects(owner).remove([path])
    assert(
      removed.data?.length === 1,
      `${tenant.id} editor delete failed: ${removed.error?.message}`
    )

    // objects: a viewer reads what an administrator assigned to them
    await upload(adminFor(tenant), tenant, bucket, 'assigned.txt', 'assigned')
    temporaryObjects.push({ tenant, bucket, path: 'assigned.txt' })
    assert(
      (await objects(viewer).download('assigned.txt')).error,
      `${tenant.id} viewer read an unassigned object`
    )
    assignObject(tenant, bucket, 'assigned.txt', viewer.user.id)
    assert(
      (await readObject(viewer.client, tenant, bucket, 'assigned.txt')).toString() === 'assigned',
      `${tenant.id} viewer could not read their object`
    )
    assert((await objects(viewer).upload('viewer.txt', 'no')).error, `${tenant.id} viewer uploaded`)
    await objects(viewer).update('assigned.txt', 'no')
    await objects(viewer).remove(['assigned.txt'])
    assert(
      (await readObject(adminFor(tenant), tenant, bucket, 'assigned.txt')).toString() ===
        'assigned',
      `${tenant.id} viewer changed or deleted their object`
    )
  }
  pass(
    'Records and Storage objects are private to their owner, and a viewer only reads, in A and B'
  )
}

// viewer reads and cannot write, editor reads and writes, and a token never crosses Projects (ADR 0003).
async function verifyViewerStorage() {
  const bucket = `poc-viewer-${randomBytes(5).toString('hex')}`
  const tableGrantRefusal = /permission denied for table objects/i
  const path = 'seed.txt'
  for (const tenant of [A, B]) {
    await ensureBucket(adminFor(tenant), bucket, false)
    temporaryBuckets.push({ tenant, name: bucket })
    await upload(adminFor(tenant), tenant, bucket, path, 'seed', { upsert: true })
    temporaryObjects.push({ tenant, bucket, path })
  }
  for (const [tenant, other] of [
    [A, B],
    [B, A],
  ]) {
    const admin = adminFor(tenant)

    const viewerUser = await userFor(tenant, 'viewer')
    const editorUser = await userFor(tenant)
    assignObject(tenant, bucket, path, viewerUser.user.id)
    const viewer = viewerUser.client.storage.from(bucket)
    const editor = editorUser.client.storage.from(bucket)

    // viewer: reads, and every write is refused by the table GRANT, not by RLS or a missing schema USAGE
    const read = await viewer.download(path)
    assert(!read.error, `${tenant.id} viewer Storage read failed: ${read.error?.message}`)
    assert(
      (await read.data.text()) === 'seed',
      `${tenant.id} viewer read different content than was stored`
    )
    for (const [action, result] of [
      ['upload', await viewer.upload('viewer.txt', 'write')],
      ['overwrite', await viewer.upload(path, 'overwritten', { upsert: true })],
    ]) {
      assert(
        tableGrantRefusal.test(result.error?.message ?? ''),
        `${tenant.id} viewer ${action}: ${result.error?.message ?? 'was accepted'}`
      )
    }
    await viewer.remove([path]) // refused or a no-op; either way the object must survive
    assert(
      (await readObject(admin, tenant, bucket, path)).toString() === 'seed',
      `${tenant.id} viewer changed or deleted an object`
    )
    const listed = await viewer.list()
    assert(
      !listed.error && listed.data.some((o) => o.name === path),
      `${tenant.id} viewer could not list the bucket: ${listed.error?.message}`
    )

    // editor: reads and uploads
    const editorPath = `${tenant.id}-editor.txt`
    const written = await editor.upload(editorPath, 'by editor')
    assert(!written.error, `${tenant.id} editor Storage upload failed: ${written.error?.message}`)
    temporaryObjects.push({ tenant, bucket, path: editorPath })
    const editorRead = await editor.download(editorPath)
    assert(
      !editorRead.error && (await editorRead.data.text()) === 'by editor',
      `${tenant.id} editor Storage read failed: ${editorRead.error?.message}`
    )

    const removed = await editor.remove([editorPath])
    assert(
      !removed.error && removed.data.length === 1,
      `${tenant.id} editor Storage delete failed: ${removed.error?.message}`
    )

    // a token for this Project does not work in the other one. Owner rules would hide the
    // object anyway, so require the signature rejection.
    for (const { token } of [viewerUser, editorUser]) {
      const own = await getAs(tenant, '/storage/v1/bucket', token)
      assert(own.response.ok, `${tenant.id} Storage refused its own token`)
      const crossed = await getAs(other, '/storage/v1/bucket', token)
      assert(
        !crossed.response.ok && /signature/i.test(JSON.stringify(crossed.body)),
        `${other.id} Storage did not reject a ${tenant.id} token (status ${crossed.response.status})`
      )
    }
  }
  pass(
    'Storage: viewer reads and every write is refused by a table GRANT, editor reads and uploads, and a token for A or B does not work in the other'
  )
}

// Central login -> Token Exchange -> per-Project supabase-js clients, all through the gateway.
const identityBase = `http://identity.localhost:${env.API_GW_PORT}`
const SEED_EMAIL = 'member@example.test'

function signHs256(secret, claims) {
  const b64 = (value) => Buffer.from(JSON.stringify(value)).toString('base64url')
  const body = `${b64({ alg: 'HS256', typ: 'JWT' })}.${b64(claims)}`
  return `${body}.${createHmac('sha256', secret).update(body).digest('base64url')}`
}

function login(email, password) {
  return responseJson(`${identityBase}/auth/v1/token?grant_type=password`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ email, password }),
  })
}

function exchange(sessionToken, project) {
  return responseJson(`${identityBase}/exchange/v1/token`, {
    method: 'POST',
    headers: { authorization: `Bearer ${sessionToken}`, 'content-type': 'application/json' },
    body: JSON.stringify({ project }),
  })
}

function clientWithToken(tenant, token) {
  const client = createClient(tenant.base, tenant.anonKey, {
    accessToken: async () => token,
    auth: { autoRefreshToken: false, persistSession: false, detectSessionInUrl: false },
  })
  clients.add(client)
  return client
}

async function verifyTokenExchange() {
  const { body: session } = await login(SEED_EMAIL, env.SEED_MEMBER_PASSWORD)
  assert(session?.access_token, 'seeded Member could not log in at the identity host')
  const memberId = session.user.id

  const tokens = {}
  for (const tenant of [A, B]) {
    const { response, body } = await exchange(session.access_token, tenant.id)
    assert(response.status === 200, `${tenant.id} exchange failed: ${response.status}`)
    tokens[tenant.id] = body.access_token
    const claims = JSON.parse(Buffer.from(body.access_token.split('.')[1], 'base64url'))
    assert(
      body.expires_in === claims.exp - claims.iat && body.expires_in <= 300,
      `${tenant.id} token lifetime is ${body.expires_in}s`
    )
    assert(claims.sub === memberId, `${tenant.id} token sub is not the central Member ID`)
    assert(
      claims.role === (tenant === A ? 'viewer' : 'editor'),
      `${tenant.id} token carries role ${claims.role}`
    )
  }

  // viewer in A: reads, cannot write
  const inA = clientWithToken(A, tokens[A.id])
  const { data: aRows, error: aRead } = await inA.from('tenant_probe').select('marker')
  assert(!aRead && aRows?.[0]?.marker === A.marker, `Member could not read in A: ${aRead?.message}`)
  const { error: aWrite } = await inA
    .from('tenant_owned_records')
    .insert({ owner_id: memberId, project_id: A.id, payload: 'exchange-viewer' })
  if (!isGrantFailure(aWrite))
    adminSql(A, "DELETE FROM public.tenant_owned_records WHERE payload LIKE 'exchange-%'")
  assert(isGrantFailure(aWrite), `Member could write in A: ${aWrite?.message}`)

  // editor in B with the same login: reads, writes, owner-scoped by the central Member ID
  const inB = clientWithToken(B, tokens[B.id])
  const { data: bRows, error: bRead } = await inB.from('tenant_probe').select('marker')
  assert(!bRead && bRows?.[0]?.marker === B.marker, `Member could not read in B: ${bRead?.message}`)
  try {
    const { error: bWrite } = await inB
      .from('tenant_owned_records')
      .insert({ owner_id: memberId, project_id: B.id, payload: 'exchange-editor' })
    assert(!bWrite, `Member could not write in B: ${bWrite?.message}`)
    const { data: own } = await inB
      .from('tenant_owned_records')
      .select('owner_id')
      .eq('payload', 'exchange-editor')
    assert(
      own?.length === 1 && own[0].owner_id === memberId,
      'owner-scoped row did not use the central Member ID'
    )
    const { error: forged } = await inB
      .from('tenant_owned_records')
      .insert({ owner_id: randomUUID(), project_id: B.id, payload: 'exchange-forged' })
    assert(isRlsFailure(forged), `forged owner was not refused by RLS: ${forged?.message}`)
  } finally {
    for (const tenant of [A, B])
      adminSql(tenant, "DELETE FROM public.tenant_owned_records WHERE payload LIKE 'exchange-%'")
  }

  // a token for A is rejected at B, and an expired token is rejected
  const cross = await fetch(`${B.base}/rest/v1/tenant_probe?select=marker`, {
    headers: { apikey: B.anonKey, authorization: `Bearer ${tokens[A.id]}` },
  })
  assert(cross.status === 401, `B accepted a token issued for A (status ${cross.status})`)
  const past = Math.floor(Date.now() / 1000) - 60
  const expired = signHs256(B.jwtSecret, {
    sub: memberId,
    role: 'editor',
    aud: 'authenticated',
    iat: past - 300,
    exp: past,
  })
  const old = await fetch(`${B.base}/rest/v1/tenant_probe?select=marker`, {
    headers: { apikey: B.anonKey, authorization: `Bearer ${expired}` },
  })
  assert(old.status === 401, `B accepted an expired token (status ${old.status})`)

  // refusals: unknown Project, bad or expired session, and a Member with no Membership
  const unknown = await exchange(session.access_token, 'poc-c')
  assert(
    unknown.response.status === 400,
    `unknown Project was not refused (status ${unknown.response.status})`
  )
  const proto = await exchange(session.access_token, '__proto__')
  assert(
    proto.response.status === 400,
    `__proto__ was not refused (status ${proto.response.status})`
  )
  const bad = await exchange('not-a-token', A.id)
  assert(
    bad.response.status === 401,
    `garbage session token was not refused (status ${bad.response.status})`
  )
  const staleSession = signHs256(env.IDENTITY_JWT_SECRET, {
    sub: memberId,
    aud: 'authenticated',
    exp: past,
  })
  assert(
    (await exchange(staleSession, A.id)).response.status === 401,
    'expired session token was accepted'
  )

  const stranger = await createStranger()
  const { body: strangerSession } = await login(stranger.email, stranger.password)
  const refused = await exchange(strangerSession.access_token, A.id)
  assert(
    refused.response.status === 403,
    `Member without Membership got status ${refused.response.status}`
  )
  pass(
    'one login: viewer in A, editor in B; 403 without Membership; unknown Project, cross-Project and expired tokens refused'
  )
}

const strangers = []
const identityAdminAuth = () =>
  `Bearer ${signHs256(env.IDENTITY_JWT_SECRET, { role: 'service_role', aud: 'authenticated', exp: Math.floor(Date.now() / 1000) + 300 })}`
async function createStranger() {
  const email = `stranger-${randomUUID()}@example.test`
  const password = randomBytes(12).toString('hex')
  const { response, body } = await responseJson(
    `http://127.0.0.1:${env.IDENTITY_ADMIN_PORT ?? '18030'}/admin/users`,
    {
      method: 'POST',
      headers: { authorization: identityAdminAuth(), 'content-type': 'application/json' },
      body: JSON.stringify({ email, password, email_confirm: true }),
    }
  )
  assert(response.ok, `could not create a Member without Membership (status ${response.status})`)
  strangers.push(body.id)
  return { email, password }
}

function composeExec(service, args, input) {
  return execFileSync(
    'docker',
    [
      'compose',
      '--project-name',
      'supabase-multitenant-dev',
      '--env-file',
      '.env.dev',
      '--file',
      'compose.yaml',
      '--file',
      'compose.full.yaml',
      'exec',
      '-T',
      service,
      ...args,
    ],
    { cwd: projectDir, encoding: 'utf8', input, stdio: ['pipe', 'pipe', 'pipe'] }
  )
}
const controlSql = (sql) =>
  composeExec('control-db', ['psql', '-U', 'postgres', '-X', '-At', '--set=ON_ERROR_STOP=1'], sql)
// Connects as the Token Exchange's own database role, with the password from the container's env.
function asExchangeRole(sql) {
  try {
    return {
      ok: true,
      out: composeExec(
        'control-db',
        [
          'sh',
          '-c',
          'PGPASSWORD="$TOKEN_EXCHANGE_DB_PASSWORD" psql -h control-db -U token_exchange -d postgres -X -At --set=ON_ERROR_STOP=1',
        ],
        sql
      ),
    }
  } catch (error) {
    return { ok: false, out: String(error.stderr ?? error.message) }
  }
}

async function adminCall(method, path, payload) {
  return responseJson(`http://127.0.0.1:${env.IDENTITY_ADMIN_PORT ?? '18030'}${path}`, {
    method,
    headers: { authorization: identityAdminAuth(), 'content-type': 'application/json' },
    body: payload ? JSON.stringify(payload) : undefined,
  })
}

const restoreRoleConstraint = ({ warn = false } = {}) => {
  const stray = Number(
    controlSql(
      "SELECT count(*) FROM identity.memberships WHERE role NOT IN ('viewer','editor')"
    ).trim()
  )
  if (warn && stray)
    console.warn(`WARN: removing ${stray} Membership row(s) with an unexpected Role`)
  controlSql(`BEGIN;
        ALTER TABLE identity.memberships DROP CONSTRAINT IF EXISTS memberships_role_check;
        DELETE FROM identity.memberships WHERE role NOT IN ('viewer','editor');
        ALTER TABLE identity.memberships ADD CONSTRAINT memberships_role_check CHECK (role IN ('viewer','editor'));
        COMMIT;`)
}

async function verifyExchangeHardening() {
  restoreRoleConstraint({ warn: true })

  // Membership changes apply on the next exchange, for a session issued before the change.
  const member = await createStranger()
  const { body: session } = await login(member.email, member.password)
  const memberId = session.user.id
  try {
    controlSql(`INSERT INTO identity.memberships VALUES ('${memberId}', 'poc-a', 'viewer')`)
    const first = await exchange(session.access_token, A.id)
    assert(
      first.response.status === 200 && claimsOf(first.body.access_token).role === 'viewer',
      'new Membership was not applied at exchange'
    )
    controlSql(
      `UPDATE identity.memberships SET role = 'editor' WHERE member_id = '${memberId}' AND project = 'poc-a'`
    )
    const changed = await exchange(session.access_token, A.id)
    assert(
      changed.response.status === 200 && claimsOf(changed.body.access_token).role === 'editor',
      'changed Role was not applied at the next exchange'
    )
    controlSql(
      `DELETE FROM identity.memberships WHERE member_id = '${memberId}' AND project = 'poc-a'`
    )
    const revoked = await exchange(session.access_token, A.id)
    assert(
      revoked.response.status === 403,
      `revoked Membership still exchanged (status ${revoked.response.status})`
    )

    // Even with bad data in the table, the exchange only emits viewer or editor.
    try {
      controlSql(`ALTER TABLE identity.memberships DROP CONSTRAINT memberships_role_check;
        INSERT INTO identity.memberships VALUES ('${memberId}', 'poc-a', 'service_role')`)
      const bad = await exchange(session.access_token, A.id)
      assert(
        bad.response.status === 403 && !bad.body?.access_token,
        `exchange issued a token for role service_role (status ${bad.response.status})`
      )
    } finally {
      restoreRoleConstraint()
    }

    // A banned, then deleted, Member is refused although the session token is still valid.
    controlSql(`INSERT INTO identity.memberships VALUES ('${memberId}', 'poc-a', 'viewer')`)
    assert(
      (await exchange(session.access_token, A.id)).response.status === 200,
      'Member could not exchange before the ban'
    )
    assert(
      (await adminCall('PUT', `/admin/users/${memberId}`, { ban_duration: '1h' })).response.ok,
      'could not ban the Member'
    )
    const banned = await exchange(session.access_token, A.id)
    assert(
      banned.response.status === 403,
      `banned Member was not refused (status ${banned.response.status})`
    )
    assert(
      (await adminCall('DELETE', `/admin/users/${memberId}`)).response.ok,
      'could not delete the Member'
    )
    const deleted = await exchange(session.access_token, A.id)
    assert(
      deleted.response.status === 401,
      `deleted Member was not refused (status ${deleted.response.status})`
    )
  } finally {
    controlSql(`DELETE FROM identity.memberships WHERE member_id = '${memberId}'`)
  }

  // The exchange's database role can read Memberships and nothing more.
  assert(
    asExchangeRole('SELECT count(*) FROM identity.memberships').ok,
    'token_exchange cannot read Memberships'
  )
  assert(
    asExchangeRole('SELECT id, banned_until, deleted_at FROM auth.users LIMIT 1').ok,
    'token_exchange cannot read Member status'
  )
  for (const [label, sql] of [
    ['insert', "INSERT INTO identity.memberships VALUES (gen_random_uuid(), 'poc-a', 'editor')"],
    ['update', "UPDATE identity.memberships SET role = 'editor'"],
    ['delete', 'DELETE FROM identity.memberships'],
    ['read password hashes', 'SELECT encrypted_password FROM auth.users LIMIT 1'],
    ['write auth.users', 'UPDATE auth.users SET banned_until = NULL'],
    ['read Storage data', 'SELECT count(*) FROM storage.buckets'],
    ['create objects', 'CREATE TABLE public.exchange_probe (id int)'],
  ]) {
    const result = asExchangeRole(sql)
    assert(
      !result.ok && /permission denied|does not exist/.test(result.out),
      `token_exchange could ${label}: ${result.out}`
    )
  }
  const flags = asExchangeRole(
    "SELECT rolsuper OR rolcreaterole OR rolcreatedb FROM pg_roles WHERE rolname = 'token_exchange'"
  )
  assert(flags.out.trim() === 'f', 'token_exchange has elevated role attributes')

  // The process holds the two Project secrets, the central verification secret, and nothing else secret.
  const exchangeEnv = composeExec('token-exchange', ['env'])
  const secretNames = exchangeEnv
    .split('\n')
    .map((line) => line.split('=')[0])
    .filter((name) => /SECRET|KEY|PASSWORD/.test(name))
    .sort()
  assert(
    secretNames.join() === 'IDENTITY_JWT_SECRET,TENANT_A_JWT_SECRET,TENANT_B_JWT_SECRET',
    `token-exchange holds unexpected secrets: ${secretNames}`
  )
  for (const name of [
    'CONTROL_DB_PASSWORD',
    'TENANT_A_ADMIN_PASSWORD',
    'TENANT_A_SERVICE_ROLE_KEY',
    'STORAGE_ADMIN_API_KEY',
  ]) {
    assert(!exchangeEnv.includes(env[name]), `token-exchange can see ${name}`)
  }
  pass(
    'Token Exchange: Membership changes apply at once, only viewer/editor issued, banned/deleted Members refused, read-only DB role, minimal secrets'
  )
}

function waitUntil(predicate, label, timeoutMs = 8000) {
  return new Promise((resolvePromise, rejectPromise) => {
    const started = Date.now()
    const timer = setInterval(() => {
      if (predicate()) {
        clearInterval(timer)
        resolvePromise()
      } else if (Date.now() - started > timeoutMs) {
        clearInterval(timer)
        rejectPromise(new Error(`Timed out waiting for ${label}`))
      }
    }, 100)
  })
}

function subscribe(channel, label) {
  return new Promise((resolvePromise, rejectPromise) => {
    const timeout = setTimeout(
      () => rejectPromise(new Error(`Realtime subscribe timed out: ${label}`)),
      15000
    )
    channel.subscribe((status, error) => {
      if (status === 'SUBSCRIBED') {
        clearTimeout(timeout)
        resolvePromise()
      } else if (status === 'CHANNEL_ERROR' || status === 'TIMED_OUT' || status === 'CLOSED') {
        clearTimeout(timeout)
        rejectPromise(
          new Error(
            `Realtime subscribe failed for ${label}: ${status}${error?.message ? ` (${error.message})` : ''}`
          )
        )
      }
    })
  })
}

async function verifyRealtime() {
  const a = userClients.get(A.id)
  const b = userClients.get(B.id)
  const aSecond = clientFor(A)
  const bClient = b.client
  await aSecond.realtime.setAuth(a.token)
  await a.client.realtime.setAuth(a.token)
  await bClient.realtime.setAuth(b.token)

  const runId = `channel-${randomBytes(6).toString('hex')}`
  const received = { a: [], b: [] }
  const channelsFor = (client, label, userKey) => {
    const channel = client.channel(runId, {
      config: {
        broadcast: { ack: true, self: false },
        presence: { key: userKey },
        postgres_changes_options: { wait: true, timeout: 12000 },
      },
    })
    channel.on('broadcast', { event: 'isolation-probe' }, ({ payload }) =>
      received[label].push(payload)
    )
    channel.on('presence', { event: 'sync' }, () => {})
    channel.on('system', {}, (payload) => received[label].push({ kind: 'system', payload }))
    channel.on(
      'postgres_changes',
      {
        event: 'INSERT',
        schema: 'public',
        table: 'tenant_owned_records',
      },
      (payload) => received[label].push({ kind: 'postgres_changes', payload })
    )
    channels.push(channel)
    return channel
  }

  const aOne = channelsFor(a.client, 'a', `user-a-${a.user.id}`)
  const aTwo = channelsFor(aSecond, 'a', `user-a-second-${a.user.id}`)
  const bOne = channelsFor(bClient, 'b', `user-b-${b.user.id}`)
  await Promise.all([
    subscribe(aOne, 'A sender'),
    subscribe(aTwo, 'A receiver'),
    subscribe(bOne, 'B receiver'),
  ])

  const sent = await aOne.send({
    type: 'broadcast',
    event: 'isolation-probe',
    payload: { marker: 'A_BROADCAST_ONLY' },
  })
  assert(sent === 'ok', 'Realtime did not acknowledge the A broadcast')
  await waitUntil(
    () => received.a.some((item) => item.marker === 'A_BROADCAST_ONLY'),
    'A broadcast delivery'
  )
  await new Promise((resolvePromise) => setTimeout(resolvePromise, 700))
  assert(
    !received.b.some((item) => item.marker === 'A_BROADCAST_ONLY'),
    'Project B received project A broadcast'
  )

  await aOne.track({ marker: 'A_PRESENCE_ONLY' })
  await waitUntil(
    () => JSON.stringify(aTwo.presenceState()).includes('A_PRESENCE_ONLY'),
    'A presence sync'
  )
  assert(
    !JSON.stringify(bOne.presenceState()).includes('A_PRESENCE_ONLY'),
    'Project B saw project A presence'
  )

  const { client: accountClient, user } = a
  const cdcProbe = `realtime-change-probe-${runId}`
  const { error: insertError } = await accountClient
    .from('tenant_owned_records')
    .insert({ owner_id: user.id, project_id: A.id, payload: cdcProbe })
  assert(!insertError, `Realtime CDC fixture insert failed: ${insertError?.message}`)
  await waitUntil(
    () =>
      received.a.some(
        (item) => item.kind === 'postgres_changes' && item.payload?.new?.payload === cdcProbe
      ),
    'A postgres_changes delivery'
  )
  await new Promise((resolvePromise) => setTimeout(resolvePromise, 700))
  assert(
    !received.b.some(
      (item) => item.kind === 'postgres_changes' && item.payload?.new?.payload === cdcProbe
    ),
    'Project B received project A database change'
  )
  pass('Realtime WebSocket Broadcast, Presence, and Postgres Changes stay within their project')
}

async function ensureBucket(admin, bucket, isPublic) {
  const { data, error } = await admin.storage.listBuckets()
  assert(!error, `Could not list Storage buckets: ${error?.message}`)
  if (data.some((candidate) => candidate.name === bucket)) return
  const { error: createError } = await admin.storage.createBucket(bucket, { public: isPublic })
  assert(!createError, `Could not create Storage bucket ${bucket}: ${createError?.message}`)
}

async function upload(admin, tenant, bucket, path, content, options = {}) {
  const { data, error } = await admin.storage.from(bucket).upload(path, content, {
    contentType: options.contentType ?? 'text/plain',
    upsert: options.upsert ?? false,
  })
  assert(!error, `${tenant.id} Storage upload failed: ${error?.message}`)
  return data
}

async function readObject(admin, tenant, bucket, path) {
  const { data, error } = await admin.storage.from(bucket).download(path)
  assert(!error && data, `${tenant.id} Storage download failed: ${error?.message}`)
  return Buffer.from(await data.arrayBuffer())
}

async function verifyStorageAndFunctions() {
  const runId = randomBytes(5).toString('hex')
  const privateBucket = `poc-private-${runId}`
  const publicBucket = `poc-public-${runId}`
  const persistentBucket = 'tenant-persistence'
  const imageBytes = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/wioAAAAASUVORK5CYII=',
    'base64'
  )
  const markers = new Map([
    [A.id, 'PERSIST_A'],
    [B.id, 'PERSIST_B'],
  ])

  for (const tenant of [A, B]) {
    const admin = adminFor(tenant)
    await ensureBucket(admin, privateBucket, false)
    await ensureBucket(admin, publicBucket, true)
    await ensureBucket(admin, persistentBucket, false)
    temporaryBuckets.push({ tenant, name: privateBucket }, { tenant, name: publicBucket })

    const sameNameContent = Buffer.from(`object belongs to ${tenant.id}`)
    await upload(admin, tenant, privateBucket, 'shared-name.txt', sameNameContent)
    temporaryObjects.push({ tenant, bucket: privateBucket, path: 'shared-name.txt' })
    const downloaded = await readObject(admin, tenant, privateBucket, 'shared-name.txt')
    assert(
      downloaded.equals(sameNameContent),
      `${tenant.id} Storage returned the wrong object bytes`
    )

    await upload(admin, tenant, publicBucket, 'pixel.png', imageBytes, { contentType: 'image/png' })
    temporaryObjects.push({ tenant, bucket: publicBucket, path: 'pixel.png' })

    await upload(
      admin,
      tenant,
      persistentBucket,
      'restart-marker.txt',
      Buffer.from(markers.get(tenant.id)),
      {
        upsert: true,
      }
    )

    const response = await fetch(
      `${tenant.base}/storage/v1/render/image/public/${publicBucket}/pixel.png?width=1&height=1`,
      { headers: { apikey: tenant.anonKey } }
    )
    assert(response.ok, `${tenant.id} image transformation failed with HTTP ${response.status}`)
    assert(
      (response.headers.get('content-type') ?? '').startsWith('image/'),
      `${tenant.id} image transformation returned no image content type`
    )
    const transformed = Buffer.from(await response.arrayBuffer())
    assert(transformed.length > 8, `${tenant.id} image transformation returned an empty image`)

    const functionResponse = await fetch(`${tenant.base}/functions/v1/tenant-probe`, {
      headers: { apikey: tenant.anonKey, authorization: `Bearer ${tenant.anonKey}` },
    })
    const functionBody = await functionResponse.json()
    assert(
      functionResponse.ok &&
        functionBody.project_id === tenant.id &&
        functionBody.marker === tenant.marker,
      `${tenant.id} Edge Function did not query its assigned database`
    )
  }

  const crossProjectObject = await fetch(
    `${B.base}/storage/v1/object/${privateBucket}/shared-name.txt`,
    {
      headers: { apikey: B.anonKey, authorization: `Bearer ${A.serviceKey}` },
    }
  )
  assert(!crossProjectObject.ok, 'Project B Storage accepted project A credentials')

  const spoofUpload = await fetch(
    `${A.base}/storage/v1/object/${privateBucket}/forwarded-host-probe.txt`,
    {
      method: 'POST',
      headers: {
        apikey: A.serviceKey,
        authorization: `Bearer ${A.serviceKey}`,
        'content-type': 'text/plain',
        'x-forwarded-host': `poc-b.localhost:${env.API_GW_PORT}`,
      },
      body: 'project-a-forwarded-host-probe',
    }
  )
  assert(
    spoofUpload.ok,
    `Gateway did not replace an untrusted forwarded-host header (HTTP ${spoofUpload.status})`
  )
  temporaryObjects.push({ tenant: A, bucket: privateBucket, path: 'forwarded-host-probe.txt' })
  const spoofedObject = await readObject(adminFor(A), A, privateBucket, 'forwarded-host-probe.txt')
  assert(
    spoofedObject.toString() === 'project-a-forwarded-host-probe',
    'Storage resolved a client-supplied forwarded-host instead of the validated gateway host'
  )

  const crossFunction = await fetch(`${B.base}/functions/v1/tenant-probe`, {
    headers: { apikey: B.anonKey, authorization: `Bearer ${A.anonKey}` },
  })
  assert(crossFunction.status === 401, 'Project B Edge Function accepted project A JWT')

  const hiddenRealtimeAdmin = await fetch(`${A.base}/realtime/v1/api/tenants`)
  const hiddenStorageAdmin = await fetch(`${A.base}/tenants/poc-a`)
  const hiddenMeta = await fetch(`${A.base}/pg/`)
  assert(
    hiddenRealtimeAdmin.status === 404 &&
      hiddenStorageAdmin.status === 404 &&
      hiddenMeta.status === 404,
    'A service administration or metadata route is reachable through the public gateway'
  )

  for (const tenant of [A, B]) {
    const studioPort = tenant === A ? env.STUDIO_A_PORT : env.STUDIO_B_PORT
    const studio = await fetch(`http://127.0.0.1:${studioPort}/api/platform/profile`)
    assert(studio.ok, `${tenant.id} Studio is not responding (HTTP ${studio.status})`)
    // The URL and key Studio's server uses must work from inside its container.
    const fromStudio = composeExec(`studio-${tenant.label.toLowerCase()}`, [
      'node',
      '-e',
      "fetch(process.env.SUPABASE_URL + '/storage/v1/bucket', { headers: { authorization: 'Bearer ' + process.env.SUPABASE_SERVICE_KEY } }).then((r) => console.log(r.status))",
    ])
    assert(
      fromStudio.trim() === '200',
      `${tenant.id} Studio cannot reach Storage through the gateway (HTTP ${fromStudio.trim()})`
    )
  }

  pass(
    'Storage/RustFS uploads, project prefixes, transformed images, trusted host routing, Edge Functions, and private Studio/meta routes work'
  )
}

async function verifyPersistence() {
  for (const tenant of [A, B]) {
    const { data, error } = await clientFor(tenant)
      .from('tenant_probe')
      .select('project_id,marker')
      .single()
    assert(
      !error && data?.marker === tenant.marker,
      `${tenant.id} database marker did not persist after restart`
    )

    const persisted = await readObject(
      adminFor(tenant),
      tenant,
      'tenant-persistence',
      'restart-marker.txt'
    )
    const expected = tenant === A ? 'PERSIST_A' : 'PERSIST_B'
    assert(
      persisted.toString() === expected,
      `${tenant.id} Storage object did not persist across database restart`
    )

    assert(
      internalAuth(tenant, '/health').name === 'GoTrue',
      `${tenant.id} Auth did not reconnect after database restart`
    )
  }
  pass('A/B Postgres, Auth, and Storage data remain available after tenant database restarts')
}

async function cleanup() {
  for (const tenant of [A, B]) {
    const ids = testUsers.filter((user) => user.tenant === tenant).map(({ id }) => `'${id}'`)
    if (!ids.length) continue
    try {
      adminSql(tenant, `DELETE FROM public.tenant_owned_records WHERE owner_id IN (${ids});`)
    } catch {
      console.warn(`WARN: ${tenant.id} test records were not deleted`)
    }
  }
  for (const { tenant, id } of testUsers) {
    const deleted = await authAdmin(tenant, 'DELETE', `/admin/users/${id}`).catch(() => null)
    if (!deleted?.response.ok) console.warn(`WARN: ${tenant.id} test User ${id} was not deleted`)
  }
  for (const id of strangers) {
    await fetch(`http://127.0.0.1:${env.IDENTITY_ADMIN_PORT ?? '18030'}/admin/users/${id}`, {
      method: 'DELETE',
      headers: { authorization: identityAdminAuth() },
    }).catch(() => {})
  }
  for (const channel of channels) {
    try {
      await channel.unsubscribe()
    } catch {
      // Cleanup should not hide the service assertion that failed.
    }
  }
  for (const { tenant, bucket, path } of temporaryObjects) {
    try {
      await adminFor(tenant).storage.from(bucket).remove([path])
    } catch {
      // Temporary test data is local-only and can be removed with the stack volumes.
    }
  }
  for (const { tenant, name } of temporaryBuckets) {
    try {
      await adminFor(tenant).storage.deleteBucket(name)
    } catch {
      // The bucket might still contain an object after a failed assertion.
    }
  }
  for (const client of clients) {
    try {
      await client.removeAllChannels()
      await client.auth.signOut({ scope: 'local' })
    } catch {
      // Avoid retaining sockets between repeated runs.
    }
  }
}

try {
  assert(['all', 'persistence', 'roles'].includes(phase), `Unknown phase: ${phase}`)
  if (phase === 'roles') {
    await verifyOwnership()
    await verifyViewerAndEditor()
    await verifyViewerStorage()
    await verifyTokenExchange()
    await verifyExchangeHardening()
  } else if (phase === 'persistence') {
    await verifyPersistence()
  } else {
    await assertIdentityRows()
    await verifyProjectAdminPathsClosed()
    await verifyProjectLogin()
    await verifyProjectIsolation()
    await verifyAccessChanges()
    await verifyAuthAndRls()
    await verifyViewerAndEditor()
    await verifyViewerStorage()
    await verifyOwnership()
    await verifyTokenExchange()
    await verifyExchangeHardening()
    await verifyRealtime()
    await verifyStorageAndFunctions()
    await verifyPersistence()
  }
} catch (error) {
  console.error(`FAIL: ${error instanceof Error ? error.message : String(error)}`)
  process.exitCode = 1
} finally {
  const watchdog = setTimeout(() => {
    console.error('FAIL: cleanup did not finish within 60 seconds')
    process.exit(1)
  }, 60_000)
  await cleanup()
  clearTimeout(watchdog)
  // An open Realtime socket can keep Node alive after every check has finished.
  process.exit(process.exitCode ?? 0)
}

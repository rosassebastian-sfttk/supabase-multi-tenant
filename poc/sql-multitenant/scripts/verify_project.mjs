#!/usr/bin/env node
import { spawnSync } from 'node:child_process'
import { createHmac, randomBytes, randomUUID } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { createClient } from '@supabase/supabase-js'

const projectDir = resolve(import.meta.dirname, '..')
const composeProjectName = process.env.POC_COMPOSE_PROJECT_NAME ?? 'supabase-multitenant-dev'
const shared = parseEnv(await readFile(resolve(projectDir, '.env.dev'), 'utf8'))
const projectId = argument('--id')
const phase = argument('--phase') ?? 'all'
const target = await loadProject(projectId)
const catalog = spawnSync(
  'python3',
  [
    '-c',
    "import json; from project_registry import list_projects; print(json.dumps([(p['id'], p['state']) for p in list_projects()]))",
  ],
  { cwd: resolve(projectDir, 'scripts'), encoding: 'utf8' }
)
if (catalog.status !== 0) throw new Error('Could not read the project catalog')
const projectIds = JSON.parse(catalog.stdout)
  .filter(([id, state]) => state === 'ready' || id === projectId)
  .map(([id]) => id)
const projects = await Promise.all(
  [...new Set(['poc-a', 'poc-b', ...projectIds, projectId])].map(loadProject)
)
const clients = new Set()
const channelOwners = []
const createdUsers = []
const buckets = []
const records = []
const foreignRecords = []
let targetAccount
let userStorageObject

function argument(flag) {
  const index = process.argv.indexOf(flag)
  return index < 0 ? undefined : process.argv[index + 1]
}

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

function composeExec(service, ...command) {
  return spawnSync(
    'docker',
    [
      'compose',
      '--project-name',
      composeProjectName,
      '--env-file',
      '.env.dev',
      '--file',
      'compose.yaml',
      '--file',
      'compose.full.yaml',
      '--file',
      '.projects/compose.generated.json',
      'exec',
      '-T',
      service,
      ...command,
    ],
    { cwd: projectDir, encoding: 'utf8', timeout: 20000 }
  )
}

function adminSql(statement) {
  const run = composeExec(
    `postgres-${target.id}`,
    'psql',
    '-U',
    'postgres',
    '-d',
    'postgres',
    '-X',
    '-At',
    '--set=ON_ERROR_STOP=1',
    '-c',
    statement
  )
  assert(run.status === 0, `${target.id} SQL failed: ${run.stderr}`)
  return run.stdout.trim()
}

function assert(condition, message) {
  if (!condition) throw new Error(message)
}

function pass(message) {
  console.log(`PASS: ${message}`)
}

function signHs256(secret, claims) {
  const encode = (value) => Buffer.from(JSON.stringify(value)).toString('base64url')
  const body = `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode(claims)}`
  return `${body}.${createHmac('sha256', secret).update(body).digest('base64url')}`
}

async function loadProject(id) {
  const prefix = `TENANT_${id.replaceAll('-', '_').toUpperCase()}`
  let values = shared
  let studioPort
  if (id === 'poc-a') {
    values = { ...shared, ...mapPrefix(shared, 'TENANT_A', prefix) }
    studioPort = shared.STUDIO_A_PORT
  } else if (id === 'poc-b') {
    values = { ...shared, ...mapPrefix(shared, 'TENANT_B', prefix) }
    studioPort = shared.STUDIO_B_PORT
  } else {
    const secrets = JSON.parse(
      await readFile(resolve(projectDir, '.projects', 'secrets', `${id}.json`), 'utf8')
    )
    values = { ...shared, ...secrets }
    studioPort = process.env.PROJECT_STUDIO_PORT
  }
  const secretKeyPrefix = id === 'poc-a' ? 'TENANT_A' : id === 'poc-b' ? 'TENANT_B' : prefix
  return {
    id,
    base: `http://${id}.localhost:${shared.API_GW_PORT}`,
    anonKey: values[`${secretKeyPrefix}_ANON_KEY`],
    serviceKey: values[`${secretKeyPrefix}_SERVICE_ROLE_KEY`],
    jwtSecret: values[`${secretKeyPrefix}_JWT_SECRET`],
    dbUser:
      id === 'poc-a'
        ? 'project_a_user'
        : id === 'poc-b'
          ? 'project_b_user'
          : `project_${id.replaceAll('-', '_')}_user`,
    dbPassword: values[`${secretKeyPrefix}_APP_PASSWORD`],
    dbAdminPassword: values[`${secretKeyPrefix}_ADMIN_PASSWORD`],
    marker:
      id === 'poc-a'
        ? 'PROJECT_A_ONLY'
        : id === 'poc-b'
          ? 'PROJECT_B_ONLY'
          : `PROJECT_${id.replaceAll('-', '_').toUpperCase()}_ONLY`,
    studioPort: studioPort && Number(studioPort),
    metaService: `meta-${id}`,
  }
}

function mapPrefix(env, from, to) {
  return Object.fromEntries(
    Object.entries(env)
      .filter(([key]) => key.startsWith(`${from}_`))
      .map(([key, value]) => [`${to}${key.slice(from.length)}`, value])
  )
}

function clientFor(project, key = project.anonKey) {
  const client = createClient(project.base, key, {
    auth: { autoRefreshToken: false, persistSession: false, detectSessionInUrl: false },
    realtime: { params: { eventsPerSecond: 50 } },
  })
  clients.add(client)
  return client
}

const admins = new Map(
  projects.map((project) => [project.id, clientFor(project, project.serviceKey)])
)

async function withTimeout(promise, label, timeoutMs = 15000) {
  let timer
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(`Timed out waiting for ${label}`)), timeoutMs)
      }),
    ])
  } finally {
    clearTimeout(timer)
  }
}

async function signIn(project) {
  const client = clientFor(project)
  const suffix = randomBytes(5).toString('hex')
  const email = `project-${suffix}@example.test`
  const password = `${randomBytes(20).toString('base64url')}Aa1!`
  const signup = await withTimeout(client.auth.signUp({ email, password }), `${project.id} signup`)
  assert(!signup.error && signup.data?.user?.id, `${project.id} Auth signup failed`)
  const login = await withTimeout(
    client.auth.signInWithPassword({ email, password }),
    `${project.id} login`
  )
  assert(!login.error && login.data?.session?.access_token, `${project.id} Auth login failed`)
  createdUsers.push({ project, id: signup.data.user.id })
  return { client, user: login.data.user, token: login.data.session.access_token }
}

async function verifyAuthAndRls() {
  const account = await signIn(target)
  assert(
    account.user.role === 'viewer',
    `${target.id} signup gave role ${account.user.role} instead of viewer`
  )
  const denied = await account.client
    .from('tenant_owned_records')
    .insert({ owner_id: account.user.id, project_id: target.id, payload: 'viewer-write' })
  assert(
    denied.error?.code === '42501',
    `${target.id} a viewer write was not refused: ${denied.error?.code}`
  )
  await ensureBucket(admins.get(target.id), 'project-user-storage', false)
  const deniedUpload = await account.client.storage
    .from('project-user-storage')
    .upload(`${account.user.id}/viewer.txt`, Buffer.from('viewer'), { contentType: 'text/plain' })
  assert(deniedUpload.error, `${target.id} a viewer could upload to Storage`)
  const promoted = await admins
    .get(target.id)
    .auth.admin.updateUserById(account.user.id, { role: 'editor' })
  assert(!promoted.error, `${target.id} Auth admin could not make its user an editor`)
  const refreshed = await account.client.auth.refreshSession()
  assert(
    !refreshed.error && refreshed.data.user?.role === 'editor',
    `${target.id} refresh did not pick up the editor role`
  )
  account.token = refreshed.data.session.access_token
  const insert = await account.client
    .from('tenant_owned_records')
    .insert({ owner_id: account.user.id, project_id: target.id, payload: `provision-${target.id}` })
    .select('id,owner_id,payload')
    .single()
  assert(
    !insert.error && insert.data?.owner_id === account.user.id,
    `${target.id} owner-scoped REST insert failed`
  )
  records.push(insert.data.id)
  const own = await account.client
    .from('tenant_owned_records')
    .select('id,owner_id')
    .eq('id', insert.data.id)
  assert(!own.error && own.data?.length === 1, `${target.id} user could not read its RLS-owned row`)
  const forged = await account.client
    .from('tenant_owned_records')
    .insert({ owner_id: randomUUID(), project_id: target.id, payload: 'forged-owner' })
  assert(forged.error, `${target.id} RLS accepted a row owned by another user`)

  const adminUser = await admins.get(target.id).auth.admin.getUserById(account.user.id)
  assert(
    !adminUser.error && adminUser.data.user?.id === account.user.id,
    `${target.id} Auth admin could not find its user`
  )

  for (const other of projects.filter((project) => project.id !== target.id)) {
    const auth = await fetch(`${other.base}/auth/v1/user`, {
      headers: { apikey: other.anonKey, authorization: `Bearer ${account.token}` },
      signal: AbortSignal.timeout(10000),
    })
    assert([401, 403].includes(auth.status), `${other.id} accepted a ${target.id} session JWT`)
    const rest = await fetch(`${other.base}/rest/v1/tenant_probe?select=project_id`, {
      headers: { apikey: other.anonKey, authorization: `Bearer ${account.token}` },
      signal: AbortSignal.timeout(10000),
    })
    assert(rest.status === 401, `${other.id} REST accepted a ${target.id} session JWT`)
  }
  for (const other of projects.filter((project) => project.id !== target.id)) {
    const rest = await fetch(`${target.base}/rest/v1/tenant_probe?select=project_id`, {
      headers: { apikey: target.anonKey, authorization: `Bearer ${other.serviceKey}` },
      signal: AbortSignal.timeout(10000),
    })
    assert(rest.status === 401, `${target.id} REST accepted ${other.id} service credentials`)
  }
  pass(`${target.id} signup, login, viewer/editor, owner RLS, and crossed Auth/REST credentials`)
  return account
}

async function ensureBucket(admin, bucket, isPublic) {
  const { data, error } = await admin.storage.listBuckets()
  assert(!error, 'Could not list Storage buckets')
  if (data.some((candidate) => candidate.name === bucket)) return
  const created = await admin.storage.createBucket(bucket, { public: isPublic })
  assert(!created.error, 'Could not create a Storage test bucket')
}

async function verifyRestGraphqlAndVector() {
  const client = clientFor(target)
  const rest = await client.from('tenant_probe').select('project_id,marker')
  assert(!rest.error && rest.data?.length === 1, `${target.id} REST probe query failed`)
  assert(
    rest.data[0].project_id === target.id && rest.data[0].marker === target.marker,
    `${target.id} REST returned another project's marker`
  )

  const nearest = await client.rpc('nearest_vector_probe', { query_embedding: '[0,0,1]' })
  assert(
    !nearest.error && nearest.data?.length === 1 && nearest.data[0].project_id === target.id,
    `${target.id} pgvector nearest-neighbor RPC returned the wrong database`
  )

  const graph = await fetch(`${target.base}/graphql/v1`, {
    method: 'POST',
    headers: {
      apikey: target.anonKey,
      authorization: `Bearer ${target.anonKey}`,
      'content-type': 'application/json',
    },
    body: JSON.stringify({
      query: 'query { tenant_probeCollection(first: 5) { edges { node { project_id marker } } } }',
    }),
    signal: AbortSignal.timeout(12000),
  })
  const graphBody = await graph.json()
  assert(
    graph.ok && JSON.stringify(graphBody).includes(target.marker),
    `${target.id} GraphQL did not return its fixture`
  )
  pass(`${target.id} REST, GraphQL, and pgvector return its own project fixture`)
}

async function waitUntil(predicate, label) {
  const deadline = Date.now() + 15000
  while (Date.now() < deadline) {
    if (predicate()) return
    await new Promise((resolvePromise) => setTimeout(resolvePromise, 100))
  }
  throw new Error(`Timed out waiting for ${label}`)
}

function waitForEvent(received, marker, label) {
  return new Promise((resolvePromise, rejectPromise) => {
    const interval = setInterval(() => {
      if (received.some((payload) => payload.marker === marker)) {
        clearInterval(interval)
        clearTimeout(timeout)
        resolvePromise()
      }
    }, 100)
    const timeout = setTimeout(() => {
      clearInterval(interval)
      rejectPromise(new Error(`Timed out waiting for ${label}`))
    }, 15000)
  })
}

function subscribe(channel, label) {
  return withTimeout(
    new Promise((resolvePromise, rejectPromise) => {
      const timeout = setTimeout(
        () => rejectPromise(new Error(`Realtime subscription timed out for ${label}`)),
        15000
      )
      channel.subscribe((status, error) => {
        if (status === 'SUBSCRIBED') {
          clearTimeout(timeout)
          resolvePromise()
        } else if (['CHANNEL_ERROR', 'TIMED_OUT', 'CLOSED'].includes(status)) {
          clearTimeout(timeout)
          const detail = error?.message ? ` (${error.message})` : ''
          const failure = new Error(
            `Realtime subscription failed for ${label}: ${status}${detail}`,
            { cause: error }
          )
          failure.status = status
          rejectPromise(failure)
        }
      })
    }),
    `${label} subscription`,
    16000
  )
}

function isAuthorizationDenial(error) {
  const cause = error?.cause
  const detail = [error?.message, cause?.message, cause?.reason, cause?.code, cause?.status]
    .filter((value) => value !== undefined && value !== null)
    .join(' ')
  return (
    error?.status === 'CHANNEL_ERROR' &&
    /\b(?:401|403)\b|unauthori[sz]ed|not\s+authorized|permission|forbidden|policy|invalid.{0,20}jwt|jwt.{0,20}(?:invalid|expired|verif)|expired.{0,20}(?:token|jwt)|(?:token|jwt).{0,20}expired|\bJwtSignatureError\b|failed to validate jwt signature/i.test(
      detail
    )
  )
}

async function verifyRealtime() {
  const received = new Map(projects.map((project) => [project.id, []]))
  const subscriptions = new Map()
  const publishers = new Map()
  const publisherSubscriptions = []
  for (const project of projects) {
    const account = await signIn(project)
    const observer = clientFor(project)
    const publisher = clientFor(project)
    await observer.realtime.setAuth(account.token)
    await publisher.realtime.setAuth(account.token)
    const observerChannel = observer.channel(`provisioning-${target.id}`, {
      config: { broadcast: { ack: true, self: false } },
    })
    const publisherChannel = publisher.channel(`provisioning-${target.id}`, {
      config: { broadcast: { ack: true, self: false } },
    })
    observerChannel.on('broadcast', { event: 'project-probe' }, ({ payload }) =>
      received.get(project.id).push(payload)
    )
    channelOwners.push(
      { client: observer, channel: observerChannel },
      { client: publisher, channel: publisherChannel }
    )
    subscriptions.set(project.id, observerChannel)
    publishers.set(project.id, publisherChannel)
    publisherSubscriptions.push(subscribe(publisherChannel, `${project.id} publisher`))
  }
  await Promise.all([
    ...[...subscriptions].map(([id, channel]) => subscribe(channel, `${id} observer`)),
    ...publisherSubscriptions,
  ])

  for (const project of projects) {
    const marker = `${target.id}-from-${project.id}`
    const sent = await publishers
      .get(project.id)
      .send({ type: 'broadcast', event: 'project-probe', payload: { marker } })
    assert(sent === 'ok', `${project.id} Realtime returned ${sent} when publishing its test event`)
    await waitForEvent(received.get(project.id), marker, `${project.id} event delivery`)
    await new Promise((resolvePromise) => setTimeout(resolvePromise, 600))
    for (const other of projects.filter((candidate) => candidate.id !== project.id)) {
      assert(
        !received.get(other.id).some((item) => item.marker === marker),
        `${other.id} received an event from ${project.id}`
      )
    }
  }
  pass(`${target.id} Realtime broadcast events arrive only in their own project on a shared topic`)
}

async function verifyRealtimeOwnership() {
  const owner = await signIn(target)
  const viewer = await signIn(target)
  const promoted = await admins
    .get(target.id)
    .auth.admin.updateUserById(owner.user.id, { role: 'editor' })
  assert(!promoted.error, `Could not promote Realtime owner: ${promoted.error?.message}`)
  const refreshed = await owner.client.auth.refreshSession()
  assert(!refreshed.error && refreshed.data.session, 'Could not refresh Realtime editor session')
  owner.token = refreshed.data.session.access_token
  await owner.client.realtime.setAuth(owner.token)
  await viewer.client.realtime.setAuth(viewer.token)

  const ownerEvents = []
  const viewerEvents = []
  const broadcasts = []
  const viewerBroadcasts = []
  const crossProjectWatches = []
  const watch = async (account, events, label) => {
    const channel = account.client
      .channel(`cdc-${randomUUID()}`, {
        config: { postgres_changes_options: { wait: true, timeout: 12000 } },
      })
      .on(
        'postgres_changes',
        { event: '*', schema: 'public', table: 'tenant_owned_records' },
        (event) => events.push(event)
      )
    channelOwners.push({ client: account.client, channel })
    await subscribe(channel, label)
  }
  await watch(owner, ownerEvents, 'editor CDC')
  await watch(viewer, viewerEvents, 'viewer CDC')

  const privateChannel = (account, id) => {
    const channel = account.client.channel(`user:${id}`, { config: { private: true } })
    channelOwners.push({ client: account.client, channel })
    return channel
  }
  const ownerChannel = privateChannel(owner, owner.user.id).on(
    'broadcast',
    { event: 'DELETE' },
    ({ payload }) => broadcasts.push(payload)
  )
  await subscribe(ownerChannel, 'owner private channel')
  const viewerChannel = privateChannel(viewer, viewer.user.id).on(
    'broadcast',
    { event: 'DELETE' },
    ({ payload }) => viewerBroadcasts.push(payload)
  )
  await subscribe(viewerChannel, 'viewer private channel')
  const forbidden = privateChannel(viewer, owner.user.id)
  const foreignChannelError = await subscribe(forbidden, 'foreign private channel').then(
    () => null,
    (error) => error
  )
  assert(
    isAuthorizationDenial(foreignChannelError),
    `A different user did not receive an authorization denial for the owner channel: ${foreignChannelError?.message ?? 'subscription succeeded'}`
  )

  const expiredClaims = JSON.parse(
    Buffer.from(owner.token.split('.')[1], 'base64url').toString('utf8')
  )
  const now = Math.floor(Date.now() / 1000)
  const expiredToken = signHs256(target.jwtSecret, {
    ...expiredClaims,
    iat: now - 600,
    exp: now - 60,
  })
  const expiredClient = clientFor(target)
  await expiredClient.realtime.setAuth(expiredToken)
  const expiredChannel = privateChannel({ client: expiredClient }, owner.user.id)
  const expiredChannelError = await subscribe(expiredChannel, 'expired JWT private channel').then(
    () => null,
    (error) => error
  )
  assert(
    isAuthorizationDenial(expiredChannelError),
    `An expired JWT did not receive an authorization denial: ${expiredChannelError?.message ?? 'subscription succeeded'}`
  )

  const otherProject = projects.find((project) => project.id !== target.id)
  assert(otherProject, `${target.id} has no second project for the crossed-token check`)
  const otherAccount = await signIn(otherProject)
  const crossedClient = clientFor(target)
  await crossedClient.realtime.setAuth(otherAccount.token)
  const crossedChannel = privateChannel({ client: crossedClient }, owner.user.id)
  const crossedChannelError = await subscribe(
    crossedChannel,
    'cross-project JWT private channel'
  ).then(
    () => null,
    (error) => error
  )
  assert(
    isAuthorizationDenial(crossedChannelError),
    `A ${otherProject.id} JWT did not receive an authorization denial in ${target.id}: ${crossedChannelError?.message ?? 'subscription succeeded'}`
  )

  for (const project of projects.filter((item) => item.id !== target.id)) {
    const account = await signIn(project)
    await account.client.realtime.setAuth(account.token)
    const events = []
    await watch(account, events, `${project.id} CDC`)
    const control = await admins
      .get(project.id)
      .from('tenant_owned_records')
      .insert({
        owner_id: account.user.id,
        project_id: project.id,
        payload: 'cross-project-control',
      })
      .select('id')
      .single()
    assert(!control.error, `${project.id} CDC control insert failed`)
    foreignRecords.push({ project, id: control.data.id })
    await waitForEventId(events, control.data.id, 'INSERT', `${project.id} CDC control`)
    crossProjectWatches.push(events)
  }

  const admin = admins.get(target.id)
  const control = await admin
    .from('tenant_owned_records')
    .insert({ owner_id: viewer.user.id, project_id: target.id, payload: 'viewer-control' })
    .select('id')
    .single()
  assert(!control.error, `Viewer control insert failed: ${control.error?.message}`)
  records.push(control.data.id)
  const hasEvent = (events, id, type) =>
    events.some((event) => event.eventType === type && (event.new?.id ?? event.old?.id) === id)
  await waitForEventId(viewerEvents, control.data.id, 'INSERT', 'viewer control insert')
  const deniedWrite = await viewer.client
    .from('tenant_owned_records')
    .insert({ owner_id: viewer.user.id, project_id: target.id, payload: 'forbidden' })
  assert(deniedWrite.error, 'Viewer could write a record')
  const inserted = await owner.client
    .from('tenant_owned_records')
    .insert({ owner_id: owner.user.id, project_id: target.id, payload: 'editor-probe' })
    .select('id')
    .single()
  assert(!inserted.error, `Editor insert failed: ${inserted.error?.message}`)
  const id = inserted.data.id
  records.push(id)
  await waitForEventId(ownerEvents, id, 'INSERT', 'editor insert')
  const updated = await owner.client
    .from('tenant_owned_records')
    .update({ payload: 'editor-updated' })
    .eq('id', id)
  assert(!updated.error, `Editor update failed: ${updated.error?.message}`)
  await waitForEventId(ownerEvents, id, 'UPDATE', 'editor update')
  const viewerUpdate = await admin
    .from('tenant_owned_records')
    .update({ payload: 'viewer-updated' })
    .eq('id', control.data.id)
  assert(!viewerUpdate.error, 'Viewer control update failed')
  await waitForEventId(viewerEvents, control.data.id, 'UPDATE', 'viewer control update')
  const deleted = await owner.client.from('tenant_owned_records').delete().eq('id', id)
  assert(!deleted.error, `Editor delete failed: ${deleted.error?.message}`)
  await waitUntil(() => broadcasts.some((event) => event.id === id), 'owner DELETE broadcast')
  await new Promise((resolvePromise) => setTimeout(resolvePromise, 1000))
  assert(
    !hasEvent(viewerEvents, id, 'INSERT') && !hasEvent(viewerEvents, id, 'UPDATE'),
    'Viewer received another user’s record'
  )
  assert(
    !hasEvent(ownerEvents, id, 'DELETE') && !hasEvent(viewerEvents, id, 'DELETE'),
    'DELETE leaked through Postgres Changes'
  )
  assert(
    !hasEvent(ownerEvents, control.data.id, 'INSERT') &&
      !hasEvent(ownerEvents, control.data.id, 'UPDATE'),
    'Editor received another user’s record'
  )
  assert(
    !viewerBroadcasts.some((event) => event.id === id),
    'Viewer received another user’s DELETE broadcast'
  )
  for (const events of crossProjectWatches) {
    assert(
      !events.some((event) => (event.new?.id ?? event.old?.id) === id),
      'Another project received a record change'
    )
  }
  pass(
    `${target.id} delivers RLS-filtered changes and private owner DELETE broadcasts, and rejects foreign, expired, and cross-project channel credentials`
  )
}

async function waitForEventId(events, id, type, label) {
  await waitUntil(
    () =>
      events.some((event) => event.eventType === type && (event.new?.id ?? event.old?.id) === id),
    label
  )
}

async function verifyStorageAndFunction() {
  const bucket = `project-check-${randomBytes(5).toString('hex')}`
  const objectPath = 'same-name.txt'
  for (const project of projects) {
    const admin = admins.get(project.id)
    const created = await admin.storage.createBucket(bucket, { public: false })
    assert(!created.error, `${project.id} could not create a private Storage bucket`)
    buckets.push({ project, bucket })
    const expected = Buffer.from(`object bytes for ${project.id}`)
    const upload = await admin.storage
      .from(bucket)
      .upload(objectPath, expected, { contentType: 'text/plain' })
    assert(!upload.error, `${project.id} Storage upload failed: ${upload.error?.message}`)
    const downloaded = await admin.storage.from(bucket).download(objectPath)
    assert(
      !downloaded.error && Buffer.from(await downloaded.data.arrayBuffer()).equals(expected),
      `${project.id} Storage returned the wrong bytes for a same-named object`
    )
  }

  const userBucket = 'project-user-storage'
  await ensureBucket(admins.get(target.id), userBucket, false)
  const membership = await admins.get(target.id).from('storage_bucket_members').insert({
    bucket_id: userBucket,
    user_id: targetAccount.user.id,
    role: 'editor',
  })
  assert(!membership.error, `${target.id} could not assign the test editor its bucket membership`)
  const userPath = `${targetAccount.user.id}/user-owned.txt`
  const userContent = Buffer.from(`authenticated upload for ${target.id}`)
  const userUpload = await targetAccount.client.storage
    .from(userBucket)
    .upload(userPath, userContent, {
      contentType: 'text/plain',
    })
  assert(!userUpload.error, `${target.id} authenticated Storage upload failed`)
  userStorageObject = { bucket: userBucket, path: userPath }
  const userDownload = await targetAccount.client.storage.from(userBucket).download(userPath)
  assert(
    !userDownload.error && Buffer.from(await userDownload.data.arrayBuffer()).equals(userContent),
    `${target.id} authenticated Storage read failed`
  )

  const persistentBucket = 'tenant-persistence'
  const persistentAdmin = admins.get(target.id)
  await ensureBucket(persistentAdmin, persistentBucket, false)
  const persistentMarker = `PERSIST_${target.id.replaceAll('-', '_').toUpperCase()}`
  const persistentUpload = await persistentAdmin.storage
    .from(persistentBucket)
    .upload('restart-marker.txt', Buffer.from(persistentMarker), {
      contentType: 'text/plain',
      upsert: true,
    })
  assert(!persistentUpload.error, `${target.id} could not prepare its Storage persistence marker`)

  const crossed = await fetch(`${target.base}/storage/v1/object/${bucket}/${objectPath}`, {
    headers: { apikey: target.anonKey, authorization: `Bearer ${projects[0].serviceKey}` },
    signal: AbortSignal.timeout(10000),
  })
  assert(!crossed.ok, `${target.id} Storage accepted another project's service key`)

  const functionResponse = await fetch(`${target.base}/functions/v1/tenant-probe`, {
    headers: { apikey: target.anonKey, authorization: `Bearer ${target.anonKey}` },
    signal: AbortSignal.timeout(30000),
  })
  const functionBody = await functionResponse.json()
  assert(
    functionResponse.ok &&
      functionBody.project_id === target.id &&
      functionBody.marker === target.marker,
    `${target.id} Edge Function did not query its dedicated database`
  )
  pass(`${target.id} Storage same-name objects and Edge Function use its own project identity`)
}

async function verifyGatewayStudioAndMeta() {
  const blocked = await Promise.all([
    fetch(`${target.base}/realtime/v1/api/tenants`, { signal: AbortSignal.timeout(10000) }),
    fetch(`${target.base}/tenants/${target.id}`, { signal: AbortSignal.timeout(10000) }),
    fetch(`${target.base}/pg/`, { signal: AbortSignal.timeout(10000) }),
  ])
  assert(
    blocked.every((response) => response.status === 404),
    `${target.id} exposed a shared-service admin route`
  )

  const unknown = await fetch(
    `http://unknown-project.localhost:${shared.API_GW_PORT}/rest/v1/tenant_probe`,
    {
      signal: AbortSignal.timeout(10000),
    }
  )
  assert(unknown.status === 404, 'Envoy routed a host absent from the project catalog')

  const studio = await fetch(`http://127.0.0.1:${target.studioPort}/api/platform/profile`, {
    signal: AbortSignal.timeout(15000),
  })
  assert(studio.ok, `${target.id} Studio did not respond successfully`)

  const meta = composeExec(
    target.metaService,
    'node',
    '-e',
    "fetch('http://localhost:8080/health').then(response => process.exit(response.ok ? 0 : 1)).catch(() => process.exit(1))"
  )
  assert(meta.status === 0, `${target.id} postgres-meta health endpoint failed`)
  pass(
    `${target.id} Studio and postgres-meta respond while public service administration routes stay blocked`
  )
}

// Queues for this Project (ADR 0009); the full matrix runs on A and B in verify_services.mjs.
async function verifyQueues(account) {
  const queue = `verify_${randomBytes(4).toString('hex')}`
  adminSql(`SELECT pgmq.create('${queue}')`)
  try {
    const queues = account.client.schema('queues')
    const sent = await queues.rpc('send', { queue_name: queue, message: { project: target.id } })
    assert(!sent.error, `${target.id} editor could not send: ${sent.error?.message}`)
    const read = await queues.rpc('read', { queue_name: queue, sleep_seconds: 0, n: 10 })
    assert(
      !read.error && read.data?.length === 1 && read.data[0].message.project === target.id,
      `${target.id} editor could not read its own message`
    )
    const viewer = await signIn(target)
    const refused = await viewer.client
      .schema('queues')
      .rpc('send', { queue_name: queue, message: {} })
    assert(refused.error?.code === '42501', `${target.id} a viewer could send to a queue`)
  } finally {
    adminSql(`SELECT pgmq.drop_queue('${queue}')`)
  }
  pass(`${target.id} editor sends and reads its queue and a viewer is refused`)
}

async function verifyCron() {
  const suffix = randomBytes(4).toString('hex')
  const table = `public.cron_probe_${suffix}`
  const job = `verify-${suffix}`
  adminSql(`CREATE TABLE ${table} (ran boolean);
    SELECT cron.schedule('${job}', '2 seconds', $$INSERT INTO ${table} VALUES (true)$$)`)
  try {
    let ran = false
    for (let attempt = 0; !ran && attempt < 20; attempt += 1) {
      await new Promise((done) => setTimeout(done, 1000))
      ran = adminSql(`SELECT count(*) > 0 FROM ${table}`) === 't'
    }
    assert(ran, `${target.id} cron job did not run`)
  } finally {
    adminSql(`SELECT cron.unschedule(jobid) FROM cron.job WHERE jobname = '${job}'`)
    adminSql(`DROP TABLE ${table}`)
  }
  pass(`${target.id} cron job runs in its own database`)
}

async function verifyPersistence() {
  const rest = await clientFor(target).from('tenant_probe').select('project_id,marker')
  assert(
    !rest.error && rest.data?.length === 1 && rest.data[0].marker === target.marker,
    `${target.id} database fixtures did not persist after service restart`
  )
  const authService =
    target.id === 'poc-a' ? 'auth-a' : target.id === 'poc-b' ? 'auth-b' : `auth-${target.id}`
  const authHealth = spawnSync(
    'docker',
    [
      'compose',
      '--project-name',
      composeProjectName,
      '--env-file',
      '.env.dev',
      '--file',
      'compose.yaml',
      '--file',
      'compose.full.yaml',
      '--file',
      '.projects/compose.generated.json',
      'exec',
      '-T',
      authService,
      'wget',
      '--no-verbose',
      '--tries=1',
      '--spider',
      'http://127.0.0.1:9999/health',
    ],
    { cwd: projectDir, encoding: 'utf8', timeout: 15000 }
  )
  assert(
    authHealth.status === 0,
    `${target.id} internal Auth health endpoint failed after service restart`
  )
  const storage = await admins
    .get(target.id)
    .storage.from('tenant-persistence')
    .download('restart-marker.txt')
  const expected = Buffer.from(`PERSIST_${target.id.replaceAll('-', '_').toUpperCase()}`)
  assert(
    !storage.error && Buffer.from(await storage.data.arrayBuffer()).equals(expected),
    `${target.id} Storage marker did not persist after PostgreSQL restart`
  )
  pass(`${target.id} project database, Auth, and Storage remain available after PostgreSQL restart`)
}

async function cleanup() {
  const failures = []
  for (const { client, channel } of channelOwners) {
    const result = await Promise.race([
      client.removeChannel(channel),
      new Promise((_, reject) =>
        setTimeout(() => reject(new Error('channel cleanup timeout')), 3000)
      ),
    ]).catch((error) => failures.push(error.message))
    void result
  }
  for (const { project, id } of foreignRecords) {
    const result = await admins.get(project.id).from('tenant_owned_records').delete().eq('id', id)
    if (result.error) failures.push('Cross-project fixture cleanup failed')
  }
  for (const recordId of records) {
    const result = await admins
      .get(target.id)
      .from('tenant_owned_records')
      .delete()
      .eq('id', recordId)
    if (result.error) failures.push('REST fixture cleanup failed')
  }
  if (userStorageObject && targetAccount) {
    const removed = await targetAccount.client.storage
      .from(userStorageObject.bucket)
      .remove([userStorageObject.path])
    if (removed.error) failures.push(`${target.id} authenticated Storage cleanup failed`)
  }
  for (const user of createdUsers) {
    const result = await admins.get(user.project.id).auth.admin.deleteUser(user.id)
    if (result.error) failures.push(`${user.project.id} Auth user cleanup failed`)
  }
  for (const { project, bucket } of buckets) {
    const removed = await admins.get(project.id).storage.from(bucket).remove(['same-name.txt'])
    if (removed.error) failures.push(`${project.id} Storage object cleanup failed`)
    const deleted = await admins.get(project.id).storage.deleteBucket(bucket)
    if (deleted.error) failures.push(`${project.id} Storage bucket cleanup failed`)
  }
  for (const client of clients) {
    await client.auth.signOut().catch(() => {})
  }
  if (failures.length) throw new Error(failures.join('; '))
}

try {
  if (!projectId)
    throw new Error(
      'Usage: node scripts/verify_project.mjs --id <project-id> [--phase all|persistence]'
    )
  if (!target.anonKey || !target.serviceKey || !target.studioPort)
    throw new Error(`Project ${target.id} is missing client configuration`)
  if (phase === 'persistence') {
    await verifyPersistence()
  } else if (phase === 'realtime') {
    await verifyRealtime()
    await verifyRealtimeOwnership()
  } else if (phase === 'all') {
    targetAccount = await verifyAuthAndRls()
    await verifyRestGraphqlAndVector()
    await verifyRealtime()
    await verifyRealtimeOwnership()
    await verifyStorageAndFunction()
    await verifyQueues(targetAccount)
    await verifyCron()
    await verifyGatewayStudioAndMeta()
    await verifyPersistence()
  } else {
    throw new Error(`Unknown phase: ${phase}`)
  }
} catch (error) {
  console.error(`FAIL: ${error.message}`)
  process.exitCode = 1
} finally {
  await cleanup().catch((error) => {
    console.error(`FAIL: verification cleanup failed (${error.message})`)
    process.exitCode = 1
  })
}

// Close lingering WebSocket and timer handles after awaited cleanup.
process.exit(process.exitCode ?? 0)

#!/usr/bin/env node
import { execFileSync } from 'node:child_process'
import { createClient } from '@supabase/supabase-js'
import { randomBytes, randomUUID } from 'node:crypto'
import { chmod, mkdir, readFile, unlink, writeFile } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'

const projectDir = resolve(import.meta.dirname, '..')
const scriptsDir = resolve(projectDir, 'scripts')
const composeName = process.env.POC_COMPOSE_PROJECT_NAME ?? 'supabase-multitenant-dev'
const phase = process.argv[2]
if (!['prepare', 'verify', 'cleanup'].includes(phase)) throw new Error('Usage: node scripts/verify_storage_persistence.mjs <prepare|verify|cleanup>')
const fixturePath = resolve(projectDir, '.projects/runtime/storage-persistence.json')
const python = `
import json
from common import tenant_configs, tenant_env
for tenant in tenant_configs():
    values = tenant_env(tenant)
    prefix = tenant['tenant_prefix']
    print(json.dumps({
        'id': tenant['id'], 'base': f"http://{tenant['id']}.localhost:{values.get('API_GW_PORT', '18000')}",
        'anonKey': values[f'{prefix}_ANON_KEY'], 'serviceKey': values[f'{prefix}_SERVICE_ROLE_KEY'],
        'dbService': tenant['db_host'], 'dbName': tenant['db_database'],
    }))
`
const projects = execFileSync('python3', ['-c', python], {
  cwd: scriptsDir, encoding: 'utf8', env: { ...process.env, POC_STACK: 'full' },
}).trim().split(/\r?\n/).map((line) => JSON.parse(line))
const clients = new Set()

function assert(condition, message) {
  if (!condition) throw new Error(message)
}

function clientFor(project, key = project.anonKey) {
  const client = createClient(project.base, key, {
    auth: { autoRefreshToken: false, persistSession: false, detectSessionInUrl: false },
  })
  clients.add(client)
  return client
}

function composeExec(service, args, input) {
  return execFileSync('docker', [
    'compose', '--project-name', composeName, '--env-file', '.env.dev',
    '--file', 'compose.yaml', '--file', 'compose.full.yaml',
    '--file', '.projects/compose.generated.json', 'exec', '-T', service, ...args,
  ], { cwd: projectDir, encoding: 'utf8', input })
}

function query(project, statement) {
  return composeExec(project.dbService, [
    'psql', '-U', 'postgres', '-d', project.dbName, '-X', '-At', '--set=ON_ERROR_STOP=1',
  ], statement).trim()
}

function hashes(project) {
  const users = query(project, "select coalesce(string_agg(id::text, ',' order by id::text), '') from auth.users;")
  const records = query(project, "select coalesce(string_agg(project_id || ':' || marker, ',' order by project_id), '') from public.tenant_probe;")
  return { users, records }
}

async function closeClients() {
  for (const client of clients) await client.auth.signOut({ scope: 'local' }).catch(() => {})
}

async function prepare() {
  try {
    const fixture = { runId: randomBytes(4).toString('hex'), projects: [] }
    const bucket = `storage-recreate-${fixture.runId}`
    for (const project of projects) {
      const service = clientFor(project, project.serviceKey)
      const email = `storage-recreate-${project.id}-${randomUUID()}@example.test`
      const password = `${randomBytes(20).toString('base64url')}Aa1!`
      const created = await service.auth.admin.createUser({ email, password, email_confirm: true, role: 'editor' })
      assert(!created.error && created.data.user?.id, `${project.id} could not create the persistence user: ${created.error?.message}`)
      const userId = created.data.user.id
      const { error: bucketError } = await service.storage.createBucket(bucket, { public: false })
      assert(!bucketError, `${project.id} could not create the persistence bucket: ${bucketError?.message}`)
      const { error: memberError } = await service.from('storage_bucket_members').insert({ bucket_id: bucket, user_id: userId, role: 'editor' })
      assert(!memberError, `${project.id} could not create the persistence membership: ${memberError?.message}`)
      const userClient = clientFor(project)
      const login = await userClient.auth.signInWithPassword({ email, password })
      assert(!login.error && login.data.session?.access_token, `${project.id} persistence user could not sign in: ${login.error?.message}`)
      const objectPath = `after-recreate-${project.id}.txt`
      const objectBytes = `persisted:${project.id}:${fixture.runId}`
      const { error: uploadError } = await userClient.storage.from(bucket).upload(objectPath, objectBytes, { contentType: 'text/plain' })
      assert(!uploadError, `${project.id} persistence user could not upload: ${uploadError?.message}`)
      fixture.projects.push({
        id: project.id, bucket, objectPath, objectBytes, userId, email, password,
        userIds: hashes(project).users,
        probeRows: hashes(project).records,
      })
      console.log(`PASS: ${project.id} persisted identity, membership, and file markers prepared`)
    }
    await mkdir(dirname(fixturePath), { recursive: true, mode: 0o700 })
    await chmod(dirname(fixturePath), 0o700)
    await writeFile(fixturePath, `${JSON.stringify(fixture, null, 2)}\n`, { mode: 0o600, flag: 'wx' })
    await chmod(fixturePath, 0o600)
    await closeClients()
  } catch (error) {
    await closeClients()
    throw error
  }
}

async function removePersisted(fixture) {
  for (const saved of fixture.projects) {
    const project = projects.find(({ id }) => id === saved.id)
    const service = clientFor(project, project.serviceKey)
    const storage = service.storage.from(saved.bucket)
    const { data: objects, error: listError } = await storage.list('', { limit: 1000 })
    assert(!listError, `${project.id} could not list its persistence bucket during cleanup: ${listError?.message}`)
    if (objects.length) {
      const { error: removeError } = await storage.remove(objects.map(({ name }) => name))
      assert(!removeError, `${project.id} could not remove persistence objects: ${removeError?.message}`)
    }
    const { error: bucketError } = await service.storage.deleteBucket(saved.bucket)
    assert(!bucketError, `${project.id} could not clean up its persistence bucket: ${bucketError?.message}`)
    const { error: userError } = await service.auth.admin.deleteUser(saved.userId)
    assert(!userError, `${project.id} could not clean up its persistence user: ${userError?.message}`)
  }
}

async function verify() {
  const fixture = JSON.parse(await readFile(fixturePath, 'utf8'))
  try {
    for (const saved of fixture.projects) {
      const project = projects.find(({ id }) => id === saved.id)
      assert(project, `Project ${saved.id} disappeared from the catalog`)
      const before = hashes(project)
      assert(before.users === saved.userIds, `${project.id} Auth user identities changed after container recreation`)
      assert(before.records === saved.probeRows, `${project.id} application records changed after container recreation`)
      const userClient = clientFor(project)
      const login = await userClient.auth.signInWithPassword({ email: saved.email, password: saved.password })
      assert(!login.error && login.data.user?.id === saved.userId, `${project.id} persisted Auth user could not log in with the same identity: ${login.error?.message}`)
      const { data: object, error: objectError } = await userClient.storage.from(saved.bucket).download(saved.objectPath)
      assert(!objectError && object, `${project.id} persisted Storage member could not read its file: ${objectError?.message}`)
      assert(await object.text() === saved.objectBytes, `${project.id} Storage file bytes changed after container recreation`)
      const service = clientFor(project, project.serviceKey)
      const { data: membership, error: membershipError } = await service.from('storage_bucket_members').select('role')
        .eq('bucket_id', saved.bucket).eq('user_id', saved.userId).single()
      assert(!membershipError && membership?.role === 'editor', `${project.id} Storage membership did not persist: ${membershipError?.message}`)
      console.log(`PASS: ${project.id} retained Auth identities, app rows, Storage membership, and file bytes after container recreation`)
    }
  } finally {
    await closeClients()
  }
  await removePersisted(fixture)
  await closeClients()
  await unlink(fixturePath)
  console.log('PASS: persistence fixtures were removed after verification')
}

async function cleanup() {
  const fixture = await readFile(fixturePath, 'utf8').then(JSON.parse, () => null)
  if (!fixture) return
  await removePersisted(fixture)
  await unlink(fixturePath)
  console.log('PASS: leftover persistence fixtures removed')
}

if (phase === 'prepare') await prepare()
else if (phase === 'cleanup') await cleanup()
else await verify()

#!/usr/bin/env node
import { execFileSync } from 'node:child_process'
import { createClient } from '@supabase/supabase-js'
import { randomBytes, randomUUID, createHmac } from 'node:crypto'
import { resolve } from 'node:path'

const projectDir = resolve(import.meta.dirname, '..')
const scriptsDir = resolve(projectDir, 'scripts')
const composeName = process.env.POC_COMPOSE_PROJECT_NAME ?? 'supabase-multitenant-dev'
const requestedIds = argument('--project-ids')?.split(',').filter(Boolean)
const python = `
import json
from common import tenant_configs, tenant_env
for tenant in tenant_configs():
    values = tenant_env(tenant)
    prefix = tenant['tenant_prefix']
    suffix = tenant['suffix']
    print(json.dumps({
        'id': tenant['id'],
        'base': f"http://{tenant['id']}.localhost:{values.get('API_GW_PORT', '18000')}",
        'anonKey': values[f'{prefix}_ANON_KEY'],
        'serviceKey': values[f'{prefix}_SERVICE_ROLE_KEY'],
        'jwtSecret': values[f'{prefix}_JWT_SECRET'],
        'dbService': tenant['db_host'],
        'dbName': tenant['db_database'],
    }))
`
const configLines = execFileSync('python3', ['-c', python], {
  cwd: scriptsDir,
  encoding: 'utf8',
  env: { ...process.env, POC_STACK: 'full' },
}).trim().split(/\r?\n/)
const allProjects = configLines.map((line) => JSON.parse(line))
const ids = requestedIds ?? allProjects.map(({ id }) => id)
const projects = ids.map((id) => allProjects.find((project) => project.id === id))
if (projects.some((project) => !project)) throw new Error(`Unknown catalog project in ${ids.join(', ')}`)
if (!projects.length) throw new Error('No projects selected for Storage verification')

const clients = new Set()
const testUsers = []
const testBuckets = []
const runId = randomBytes(4).toString('hex')
const bucket = `storage-pr3-${runId}`
const publicBucket = `${bucket}-public`
const privatePath = 'service-owned.txt'
const imagePath = 'tiny.png'

function argument(name) {
  const index = process.argv.indexOf(name)
  return index < 0 ? undefined : process.argv[index + 1]
}

function assert(condition, message) {
  if (!condition) throw new Error(message)
}

function pass(message) {
  console.log(`PASS: ${message}`)
}

function clientFor(project, key = project.anonKey, token) {
  const client = createClient(project.base, key, {
    ...(token ? { accessToken: async () => token } : {}),
    auth: { autoRefreshToken: false, persistSession: false, detectSessionInUrl: false },
  })
  clients.add(client)
  return client
}

function adminFor(project) {
  return clientFor(project, project.serviceKey)
}

async function createAccount(project, role) {
  const service = adminFor(project)
  const email = `storage-${role}-${randomUUID()}@example.test`
  const password = `${randomBytes(20).toString('base64url')}Aa1!`
  const created = await service.auth.admin.createUser({ email, password, email_confirm: true, role })
  assert(!created.error && created.data.user?.id, `${project.id} could not create a ${role} fixture user: ${created.error?.message}`)
  testUsers.push({ project, id: created.data.user.id })
  const client = clientFor(project)
  const login = await client.auth.signInWithPassword({ email, password })
  assert(!login.error && login.data.session?.access_token, `${project.id} could not sign in ${role} fixture: ${login.error?.message}`)
  assert(login.data.user?.role === role, `${project.id} Auth issued role ${login.data.user?.role} for ${role}`)
  return { id: created.data.user.id, client, token: login.data.session.access_token, role }
}

async function ensureTableReady(project) {
  const admin = adminFor(project)
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const { error } = await admin.from('storage_bucket_members').select('bucket_id').limit(1)
    if (!error) return
    await new Promise((resolvePromise) => setTimeout(resolvePromise, 250))
  }
  throw new Error(`${project.id} PostgREST did not load storage_bucket_members`)
}

async function createBucket(project, id, isPublic) {
  const { error } = await adminFor(project).storage.createBucket(id, { public: isPublic })
  assert(!error, `${project.id} could not create ${id}: ${error?.message}`)
  testBuckets.push({ project, id })
}

async function addMember(project, user, bucketId, role) {
  const { error } = await adminFor(project).from('storage_bucket_members').insert({
    bucket_id: bucketId,
    user_id: user.id,
    role,
  })
  assert(!error, `${project.id} could not add ${role} bucket membership: ${error?.message}`)
}

function composeExec(service, args, input) {
  return execFileSync('docker', [
    'compose', '--project-name', composeName, '--env-file', '.env.dev',
    '--file', 'compose.yaml', '--file', 'compose.full.yaml',
    '--file', '.projects/compose.generated.json', 'exec', '-T', service, ...args,
  ], { cwd: projectDir, encoding: 'utf8', input })
}

function sql(project, statement) {
  return composeExec(project.dbService, [
    'psql', '-U', 'postgres', '-d', project.dbName, '-X', '-At', '--set=ON_ERROR_STOP=1',
  ], statement).trim()
}

function requestUrl(project, path) {
  return new URL(path, project.base).toString()
}

async function rawRequest(project, path, options = {}) {
  const { token, ...init } = options
  const headers = new Headers(init.headers)
  const effectiveApiKey = Object.hasOwn(options, 'apiKey') ? options.apiKey : project.anonKey
  if (effectiveApiKey) headers.set('apikey', effectiveApiKey)
  if (token) headers.set('authorization', `Bearer ${token}`)
  return fetch(requestUrl(project, path), { ...init, headers, signal: AbortSignal.timeout(15000) })
}

async function responseText(response) {
  return response.text()
}

async function expectAuthorizationDenial(response, label) {
  const body = await responseText(response)
  assert([400, 401, 403, 404].includes(response.status), `${label} returned HTTP ${response.status}, expected an authorization denial. Body: ${body.slice(0, 240)}`)
  assert(!/ECONNREFUSED|ECONNRESET|fetch failed|timed out|network error/i.test(body), `${label} failed because of a connection issue. Body: ${body.slice(0, 240)}`)
  assert(/AccessDenied|unauthorized|not authorized|JWT|permission denied|row-level security|not found|signature/i.test(body), `${label} did not identify an authorization or object-visibility denial. Body: ${body.slice(0, 240)}`)
}

async function expectSdkDenial(result, label) {
  const error = result.error
  assert(error, `${label} unexpectedly succeeded`)
  const message = `${error.name ?? ''} ${error.message ?? ''} ${error.statusCode ?? error.status ?? ''}`
  assert(!/ECONNREFUSED|ECONNRESET|fetch failed|timed out|network error/i.test(message), `${label} failed because of a connection issue: ${message}`)
  assert(/AccessDenied|unauthorized|not authorized|JWT|permission denied|row-level security|not found|signature|400|401|403/i.test(message), `${label} was not denied by authorization: ${message}`)
}

function signJwt(secret, claims) {
  const encode = (value) => Buffer.from(JSON.stringify(value)).toString('base64url')
  const body = `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode(claims)}`
  return `${body}.${createHmac('sha256', secret).update(body).digest('base64url')}`
}

async function replaceAndRead(account, bucketId, path, value) {
  const { error } = await account.client.storage.from(bucketId).update(path, Buffer.from(value), {
    contentType: 'text/plain',
  })
  assert(!error, `${account.role} could not replace its permitted object: ${error?.message}`)
  const { data, error: readError } = await account.client.storage.from(bucketId).download(path)
  assert(!readError && data, `${account.role} could not read its replaced object: ${readError?.message}`)
  return Buffer.from(await data.arrayBuffer()).toString()
}

async function verifyProject(project) {
  const service = adminFor(project)
  await createBucket(project, bucket, false)
  await createBucket(project, publicBucket, true)
  await ensureTableReady(project)

  const viewerAdminMembership = await createAccount(project, 'viewer')
  const editorViewerMembership = await createAccount(project, 'editor')
  const editorMember = await createAccount(project, 'editor')
  const bucketAdmin = await createAccount(project, 'editor')
  const outsider = await createAccount(project, 'editor')
  await addMember(project, viewerAdminMembership, bucket, 'admin')
  await addMember(project, editorViewerMembership, bucket, 'viewer')
  await addMember(project, editorMember, bucket, 'editor')
  await addMember(project, bucketAdmin, bucket, 'admin')

  const serviceBytes = Buffer.from(`service-owned-${project.id}`)
  const { error: privateUploadError } = await service.storage.from(bucket).upload(privatePath, serviceBytes, { contentType: 'text/plain' })
  assert(!privateUploadError, `${project.id} could not seed its private object: ${privateUploadError?.message}`)

  const { error: viewerReadError, data: viewerRead } = await viewerAdminMembership.client.storage.from(bucket).download(privatePath)
  assert(!viewerReadError && viewerRead, `${project.id} viewer with admin bucket membership could not read: ${viewerReadError?.message}`)
  const { error: viewerWriteError } = await viewerAdminMembership.client.storage.from(bucket).upload('viewer-denied.txt', 'denied')
  await expectSdkDenial({ error: viewerWriteError }, `${project.id} project viewer with admin bucket membership upload`)
  const viewerReplace = await rawRequest(project, `/storage/v1/object/${bucket}/${privatePath}`, {
    method: 'PUT', token: viewerAdminMembership.token, headers: { 'content-type': 'text/plain', 'x-upsert': 'true' }, body: 'viewer-overwrite',
  })
  await expectAuthorizationDenial(viewerReplace, `${project.id} viewer replacement with admin bucket membership`)
  const viewerMembershipWrite = await viewerAdminMembership.client.from('storage_bucket_members').update({ role: 'editor' })
    .eq('bucket_id', bucket).eq('user_id', editorViewerMembership.id).select('role')
  assert(viewerMembershipWrite.error, `${project.id} project viewer managed bucket memberships`)
  pass(`${project.id} viewer keeps read-only access even with an admin bucket membership`)

  const { error: editorReadError } = await editorViewerMembership.client.storage.from(bucket).download(privatePath)
  assert(!editorReadError, `${project.id} editor with viewer membership could not read: ${editorReadError?.message}`)
  const { error: editorViewerWrite } = await editorViewerMembership.client.storage.from(bucket).upload('editor-viewer-denied.txt', 'denied')
  await expectSdkDenial({ error: editorViewerWrite }, `${project.id} editor with viewer bucket membership upload`)
  pass(`${project.id} editor requires an editor or admin bucket membership to write`)

  const ownPath = 'editor-owned.txt'
  const { error: ownUploadError } = await editorMember.client.storage.from(bucket).upload(ownPath, 'v1', { contentType: 'text/plain' })
  assert(!ownUploadError, `${project.id} editor member could not upload its own object: ${ownUploadError?.message}`)
  const { data: listed, error: listError } = await editorMember.client.storage.from(bucket).list('', { search: ownPath })
  assert(!listError && listed.some((item) => item.name === ownPath), `${project.id} editor member could not list its object: ${listError?.message}`)
  assert(await replaceAndRead(editorMember, bucket, ownPath, 'v2') === 'v2', `${project.id} editor replacement did not persist`)
  const { data: ownRemoved, error: ownRemoveError } = await editorMember.client.storage.from(bucket).remove([ownPath])
  assert(!ownRemoveError && ownRemoved?.length === 1, `${project.id} editor could not delete its own object: ${ownRemoveError?.message}`)

  const foreignReplace = await rawRequest(project, `/storage/v1/object/${bucket}/${privatePath}`, {
    method: 'PUT', token: editorMember.token, headers: { 'content-type': 'text/plain', 'x-upsert': 'true' }, body: 'foreign-overwrite',
  })
  await expectAuthorizationDenial(foreignReplace, `${project.id} editor replacement of a foreign object`)
  const { error: foreignDeleteError } = await editorMember.client.storage.from(bucket).remove([privatePath])
  if (foreignDeleteError) await expectSdkDenial({ error: foreignDeleteError }, `${project.id} editor deletion of a foreign object`)
  const { data: unchangedPrivate, error: unchangedError } = await service.storage.from(bucket).download(privatePath)
  assert(!unchangedError && Buffer.from(await unchangedPrivate.arrayBuffer()).equals(serviceBytes), `${project.id} denied editor operations changed a foreign object's bytes`)
  pass(`${project.id} editor replaces and deletes only objects it owns`)

  const outsiderRead = await rawRequest(project, `/storage/v1/object/${bucket}/${privatePath}`, { token: outsider.token })
  await expectAuthorizationDenial(outsiderRead, `${project.id} editor without bucket membership read`)
  const outsiderUpload = await rawRequest(project, `/storage/v1/object/${bucket}/outsider-denied.txt`, {
    method: 'POST', token: outsider.token, headers: { 'content-type': 'text/plain' }, body: 'denied',
  })
  await expectAuthorizationDenial(outsiderUpload, `${project.id} editor without bucket membership upload`)
  pass(`${project.id} project editor without bucket membership cannot read or write private objects`)

  const viewerId = viewerAdminMembership.id
  const promote = await bucketAdmin.client.from('storage_bucket_members').update({ role: 'editor' })
    .eq('bucket_id', bucket).eq('user_id', viewerId).select('role')
  assert(!promote.error && promote.data?.length === 1, `${project.id} bucket admin could not promote another member: ${promote.error?.message}`)
  const promotedPath = 'promoted-viewer.txt'
  const stillViewerWrite = await viewerAdminMembership.client.storage.from(bucket).upload(promotedPath, 'denied')
  await expectSdkDenial({ error: stillViewerWrite.error }, `${project.id} viewer with editor bucket membership`)
  const authRoleUpdate = await service.auth.admin.updateUserById(viewerId, { role: 'editor' })
  assert(!authRoleUpdate.error, `${project.id} project admin could not assign the independent editor Auth role`)
  const refreshed = await viewerAdminMembership.client.auth.refreshSession()
  assert(!refreshed.error && refreshed.data.user?.role === 'editor', `${project.id} Auth role update did not take effect after refresh`)
  viewerAdminMembership.token = refreshed.data.session.access_token
  const promotedWrite = await viewerAdminMembership.client.storage.from(bucket).upload(promotedPath, 'promoted')
  assert(!promotedWrite.error, `${project.id} project editor with editor bucket membership could not write: ${promotedWrite.error?.message}`)
  const demote = await bucketAdmin.client.from('storage_bucket_members').update({ role: 'viewer' })
    .eq('bucket_id', bucket).eq('user_id', viewerId).select('role')
  assert(!demote.error && demote.data?.length === 1, `${project.id} bucket admin could not demote another member: ${demote.error?.message}`)
  const demotedWrite = await viewerAdminMembership.client.storage.from(bucket).upload('demoted-viewer.txt', 'denied')
  await expectSdkDenial({ error: demotedWrite.error }, `${project.id} demoted viewer upload`)
  pass(`${project.id} changing membership takes effect immediately while project Auth roles remain separate`)

  const editorMembershipChange = await editorMember.client.from('storage_bucket_members').update({ role: 'admin' })
    .eq('bucket_id', bucket).eq('user_id', viewerId).select('role')
  assert(!editorMembershipChange.error && editorMembershipChange.data?.length === 0, `${project.id} bucket editor changed another member`)
  const ownMembershipChange = await bucketAdmin.client.from('storage_bucket_members').update({ role: 'viewer' })
    .eq('bucket_id', bucket).eq('user_id', bucketAdmin.id).select('role')
  assert(!ownMembershipChange.error && ownMembershipChange.data?.length === 0, `${project.id} bucket admin changed its own membership`)
  const ownMembershipDelete = await bucketAdmin.client.from('storage_bucket_members').delete()
    .eq('bucket_id', bucket).eq('user_id', bucketAdmin.id).select('user_id')
  assert(!ownMembershipDelete.error && ownMembershipDelete.data?.length === 0, `${project.id} bucket admin deleted its own membership`)
  pass(`${project.id} only a project editor with bucket admin membership can manage other members`)

  const adminReplacement = await replaceAndRead(bucketAdmin, bucket, privatePath, 'admin-replaced')
  assert(adminReplacement === 'admin-replaced', `${project.id} bucket admin did not replace a foreign object`)
  const adminDeletePath = 'admin-delete.txt'
  const { error: adminSeedError } = await service.storage.from(bucket).upload(adminDeletePath, 'admin-delete-target')
  assert(!adminSeedError, `${project.id} could not seed an admin delete target: ${adminSeedError?.message}`)
  const { data: adminRemoved, error: adminRemoveError } = await bucketAdmin.client.storage.from(bucket).remove([adminDeletePath])
  assert(!adminRemoveError && adminRemoved?.length === 1, `${project.id} bucket admin could not delete a foreign object: ${adminRemoveError?.message}`)
  pass(`${project.id} bucket admin can replace and delete another member's objects`)

  const { error: addMemberError } = await bucketAdmin.client.from('storage_bucket_members').insert({
    bucket_id: bucket, user_id: outsider.id, role: 'viewer',
  })
  assert(!addMemberError, `${project.id} bucket admin could not add a member: ${addMemberError?.message}`)
  const newlyAddedRead = await outsider.client.storage.from(bucket).download(privatePath)
  assert(!newlyAddedRead.error, `${project.id} new bucket member could not read: ${newlyAddedRead.error?.message}`)
  const { error: removeMemberError } = await bucketAdmin.client.from('storage_bucket_members').delete()
    .eq('bucket_id', bucket).eq('user_id', outsider.id)
  assert(!removeMemberError, `${project.id} bucket admin could not remove another member: ${removeMemberError?.message}`)
  await expectSdkDenial(await outsider.client.storage.from(bucket).download(privatePath), `${project.id} removed bucket member read`)
  pass(`${project.id} bucket admin adds and removes other members, and removal revokes access`)

  const cascadeUser = await createAccount(project, 'editor')
  await addMember(project, cascadeUser, bucket, 'viewer')
  const { error: deleteUserError } = await service.auth.admin.deleteUser(cascadeUser.id)
  assert(!deleteUserError, `${project.id} could not remove the cascade fixture user: ${deleteUserError?.message}`)
  testUsers.splice(testUsers.findIndex((user) => user.id === cascadeUser.id), 1)
  const { data: orphan, error: orphanError } = await service.from('storage_bucket_members').select('user_id')
    .eq('bucket_id', bucket).eq('user_id', cascadeUser.id)
  assert(!orphanError && orphan.length === 0, `${project.id} Auth user deletion left an orphaned bucket membership`)
  pass(`${project.id} deleting an Auth user cascades its bucket membership`)

  const publicBytes = Buffer.from('public-storage-object')
  const { error: publicUploadError } = await service.storage.from(publicBucket).upload('public.txt', publicBytes, { contentType: 'text/plain' })
  assert(!publicUploadError, `${project.id} could not seed its public object: ${publicUploadError?.message}`)
  const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/r9sAAAAASUVORK5CYII=', 'base64')
  const { error: imageUploadError } = await service.storage.from(publicBucket).upload(imagePath, png, { contentType: 'image/png' })
  assert(!imageUploadError, `${project.id} could not seed its public image: ${imageUploadError?.message}`)
  const publicPath = `/storage/v1/object/public/${publicBucket}/public.txt`
  const publicGet = await rawRequest(project, publicPath, { apiKey: undefined })
  assert(publicGet.status === 200 && Buffer.from(await publicGet.arrayBuffer()).equals(publicBytes), `${project.id} public GET without API key failed`)
  const publicHead = await rawRequest(project, publicPath, { method: 'HEAD', apiKey: undefined })
  assert(publicHead.status === 200 && Number(publicHead.headers.get('content-length')) === publicBytes.length, `${project.id} public HEAD without API key failed`)
  const imageUrl = `/storage/v1/render/image/public/${publicBucket}/${imagePath}?width=1&height=1`
  const imageGet = await rawRequest(project, imageUrl, { apiKey: undefined })
  assert(imageGet.status === 200 && (await imageGet.arrayBuffer()).byteLength > 0, `${project.id} public image GET without API key failed (HTTP ${imageGet.status})`)
  const imageHead = await rawRequest(project, imageUrl, { method: 'HEAD', apiKey: undefined })
  assert(imageHead.status === 200, `${project.id} public image HEAD without API key failed (HTTP ${imageHead.status})`)
  const publicWrite = await rawRequest(project, `/storage/v1/object/${publicBucket}/no-key.txt`, {
    method: 'POST', apiKey: undefined, headers: { 'content-type': 'text/plain' }, body: 'denied',
  })
  await expectAuthorizationDenial(publicWrite, `${project.id} public bucket write without API key`)
  const tusPreflight = await rawRequest(project, '/storage/v1/upload/resumable', {
    method: 'OPTIONS',
    apiKey: undefined,
    headers: {
      origin: 'http://localhost:18010',
      'access-control-request-method': 'POST',
      'access-control-request-headers': 'authorization,apikey,content-type,tus-resumable,upload-length,upload-metadata,upload-offset,upload-concat,upload-defer-length,x-source',
    },
  })
  assert(tusPreflight.ok, `${project.id} Storage TUS preflight failed (HTTP ${tusPreflight.status})`)
  const allowedHeaders = tusPreflight.headers.get('access-control-allow-headers')?.toLowerCase() ?? ''
  for (const header of ['tus-resumable', 'upload-length', 'upload-offset', 'x-source']) {
    assert(allowedHeaders.includes(header), `${project.id} Storage CORS omitted ${header}`)
  }
  pass(`${project.id} public object and image GET/HEAD work without API key; TUS CORS passes and writes stay protected`)

  const ownerPath = 'signed-owner.txt'
  const { error: signedObjectError } = await editorMember.client.storage.from(bucket).upload(ownerPath, 'signed-private-bytes')
  assert(!signedObjectError, `${project.id} editor could not create a signed URL fixture: ${signedObjectError?.message}`)
  const { data: signed, error: signError } = await editorMember.client.storage.from(bucket).createSignedUrl(ownerPath, 60)
  assert(!signError && signed?.signedUrl, `${project.id} editor could not sign its object: ${signError?.message}`)
  const signedPath = new URL(signed.signedUrl, project.base).pathname + new URL(signed.signedUrl, project.base).search
  const signedRead = await rawRequest(project, signedPath, { apiKey: undefined })
  assert(signedRead.status === 200 && (await signedRead.text()) === 'signed-private-bytes', `${project.id} signed URL did not work without an API key`)
  const signedUrl = new URL(signedPath, project.base)
  signedUrl.searchParams.set('token', `${signedUrl.searchParams.get('token')}x`)
  await expectAuthorizationDenial(await fetch(signedUrl, { signal: AbortSignal.timeout(15000) }), `${project.id} tampered signed URL`)
  const otherObjectUrl = new URL(signedPath, project.base)
  otherObjectUrl.pathname = otherObjectUrl.pathname.replace(ownerPath, 'different-object.txt')
  await expectAuthorizationDenial(await fetch(otherObjectUrl, { signal: AbortSignal.timeout(15000) }), `${project.id} signed URL used for a different object`)
  const { data: expired, error: expiredSignError } = await editorMember.client.storage.from(bucket).createSignedUrl(ownerPath, 1)
  assert(!expiredSignError && expired?.signedUrl, `${project.id} could not create an expiring signed URL`)
  await new Promise((resolvePromise) => setTimeout(resolvePromise, 1200))
  const expiredUrl = new URL(expired.signedUrl, project.base)
  await expectAuthorizationDenial(await fetch(expiredUrl, { signal: AbortSignal.timeout(15000) }), `${project.id} expired signed URL`)
  const claims = JSON.parse(Buffer.from(editorMember.token.split('.')[1], 'base64url').toString())
  const expiredJwt = signJwt(project.jwtSecret, { ...claims, iat: Math.floor(Date.now() / 1000) - 120, exp: Math.floor(Date.now() / 1000) - 60 })
  const expiredRead = await rawRequest(project, `/storage/v1/object/${bucket}/${ownerPath}`, { token: expiredJwt })
  await expectAuthorizationDenial(expiredRead, `${project.id} expired Auth JWT`)
  pass(`${project.id} signed URLs are object-bound, tamper-resistant, and expire; expired user JWTs are refused`)

  const crossProject = projects.find((candidate) => candidate.id !== project.id)
  if (crossProject) {
    const crossKey = await rawRequest(crossProject, `/storage/v1/object/${bucket}/${ownerPath}`, {
      apiKey: project.anonKey, token: project.serviceKey,
    })
    await expectAuthorizationDenial(crossKey, `${crossProject.id} credentials from ${project.id}`)
    const crossJwt = await rawRequest(crossProject, `/storage/v1/object/${bucket}/${privatePath}`, {
      token: editorMember.token,
    })
    await expectAuthorizationDenial(crossJwt, `${crossProject.id} Auth JWT from ${project.id}`)
    pass(`${crossProject.id} rejects ${project.id} API keys, service credentials, and user JWTs`)
  }

  const before = sql(project, `
    select (select count(*) from storage.objects where bucket_id = '${bucket}') || '|' ||
      (select count(*) from public.storage_bucket_members where bucket_id = '${bucket}') || '|' ||
      (select count(*) from pg_policies where schemaname = 'storage' and tablename = 'objects') || '|' ||
      (select count(*) from pg_policies where schemaname = 'storage' and tablename = 'buckets') || '|' ||
      (select count(*) from pg_policies where schemaname = 'public' and tablename = 'storage_bucket_members');
  `)
  assert(before === '3|4|4|1|4', `${project.id} unexpected Storage objects, memberships, or policies before idempotency run: ${before}`)
  execFileSync('python3', ['scripts/apply_storage_permissions.py', '--tenant-id', project.id], {
    cwd: projectDir, env: { ...process.env, POC_STACK: 'full' }, stdio: 'inherit',
  })
  execFileSync('python3', ['scripts/apply_storage_permissions.py', '--tenant-id', project.id], {
    cwd: projectDir, env: { ...process.env, POC_STACK: 'full' }, stdio: 'inherit',
  })
  await ensureTableReady(project)
  const after = sql(project, `
    select (select count(*) from storage.objects where bucket_id = '${bucket}') || '|' ||
      (select count(*) from public.storage_bucket_members where bucket_id = '${bucket}') || '|' ||
      (select count(*) from pg_policies where schemaname = 'storage' and tablename = 'objects') || '|' ||
      (select count(*) from pg_policies where schemaname = 'storage' and tablename = 'buckets') || '|' ||
      (select count(*) from pg_policies where schemaname = 'public' and tablename = 'storage_bucket_members');
  `)
  assert(after === before, `${project.id} repeated permission updates changed objects, memberships, or policy counts: ${before} -> ${after}`)
  const { data: preserved, error: preservedError } = await service.storage.from(publicBucket).download('public.txt')
  assert(!preservedError && Buffer.from(await preserved.arrayBuffer()).equals(publicBytes), `${project.id} permission updates lost Storage file data`)
  const { data: survived, error: survivedError } = await service.storage.from(bucket).download(ownerPath)
  assert(!survivedError && (await survived.text()) === 'signed-private-bytes', `${project.id} permission updates lost a private object`)
  pass(`${project.id} repeated permission reconciliation preserves files, memberships, and a single policy set`)
}

async function cleanup() {
  const failures = []
  for (const { project, id } of testBuckets.reverse()) {
    const storage = adminFor(project).storage
    const { data: objects, error: listError } = await storage.from(id).list('', { limit: 1000 })
    if (listError) failures.push(`${project.id} bucket ${id} object listing: ${listError.message}`)
    else if (objects.length) {
      const { error: removeError } = await storage.from(id).remove(objects.map(({ name }) => name))
      if (removeError) failures.push(`${project.id} bucket ${id} object removal: ${removeError.message}`)
    }
    const { error } = await storage.deleteBucket(id)
    if (error && !/not found/i.test(error.message)) failures.push(`${project.id} bucket ${id}: ${error.message}`)
  }
  for (const { project, id } of testUsers.reverse()) {
    const { error } = await adminFor(project).auth.admin.deleteUser(id)
    if (error && !/not found/i.test(error.message)) failures.push(`${project.id} user ${id}: ${error.message}`)
  }
  for (const client of clients) await client.auth.signOut({ scope: 'local' }).catch(() => {})
  if (failures.length) throw new Error(`Storage fixture cleanup failed: ${failures.join('; ')}`)
}

try {
  for (const project of projects) await verifyProject(project)
  pass(`Storage role and membership matrix verified for ${projects.map(({ id }) => id).join(', ')}`)
} finally {
  await cleanup()
}

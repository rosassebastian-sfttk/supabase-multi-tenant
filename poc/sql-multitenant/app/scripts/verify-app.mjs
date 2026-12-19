#!/usr/bin/env node
/**
 * Permission matrix for every project listed in public/projects.json, run with the same
 * public keys and pre-created users the browser app uses. Prints PASS/FAIL lines and exits
 * with code 1 if any check fails, so the output can be pasted into a PR.
 *
 *   npm run config && node scripts/ensure-test-users.mjs && npm run verify
 *
 * It covers what the browser UI shows: sign-in per role, CRUD with Row Level Security,
 * Storage upload / list / download / replace / delete, signed URLs, bucket-member roles,
 * a non-member, public links without keys, and tokens of one project against another.
 */
import { createClient } from '@supabase/supabase-js'
import { randomBytes } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const publicDir = resolve(dirname(fileURLToPath(import.meta.url)), '..', 'public')
const projects = JSON.parse(await readFile(resolve(publicDir, 'projects.json'), 'utf8'))
const testUsers = JSON.parse(await readFile(resolve(publicDir, 'test-users.json'), 'utf8'))

let failures = 0
let total = 0

function check(name, condition, detail = '') {
  total += 1
  if (condition) {
    console.log(`PASS: ${name}`)
  } else {
    failures += 1
    console.log(`FAIL: ${name}${detail ? ` — ${detail}` : ''}`)
  }
}

const describe = (error) => (error ? `${error.message ?? error}` : 'no error')

function newClient(project) {
  return createClient(project.url, project.anonKey, {
    auth: { persistSession: false, autoRefreshToken: false, detectSessionInUrl: false },
  })
}

async function signInAs(project, spec) {
  const client = newClient(project)
  const { data, error } = await client.auth.signInWithPassword({ email: spec.email, password: spec.password })
  if (error || !data.session) throw new Error(`${project.id}: sign-in as ${spec.key} failed: ${describe(error)}`)
  return { client, userId: data.user.id, token: data.session.access_token }
}

async function nonMember(project) {
  const email = `nonmember-${project.id}@example.test`
  const password = 'NonMember-local-1!'
  const client = newClient(project)
  let { data, error } = await client.auth.signInWithPassword({ email, password })
  if (error) {
    const signUp = await client.auth.signUp({ email, password })
    if (signUp.error) throw new Error(`${project.id}: could not create the non-member: ${describe(signUp.error)}`)
    ;({ data, error } = await client.auth.signInWithPassword({ email, password }))
    if (error) throw new Error(`${project.id}: non-member sign-in failed: ${describe(error)}`)
  }
  return { client, userId: data.user.id, token: data.session.access_token }
}

// Row Level Security hides rows: a blocked write returns success with zero rows. These helpers
// turn "error or zero rows" into a single boolean.
async function writeWasBlocked(promise) {
  const { data, error } = await promise
  return Boolean(error) || !data || data.length === 0
}

async function verifyProject(project) {
  const specs = testUsers.find((entry) => entry.id === project.id)?.users
  if (!specs) {
    check(`${project.id}: test users exist`, false, 'run "node scripts/ensure-test-users.mjs" first')
    return
  }
  const spec = (key) => specs.find((user) => user.key === key)
  const editor = await signInAs(project, spec('editor'))
  const viewer = await signInAs(project, spec('viewer'))
  const admin = await signInAs(project, spec('admin'))
  const bucket = project.bucket
  const run = randomBytes(4).toString('hex')
  const folder = `verify-${run}`
  const cleanupPaths = []
  const cleanupRecords = []
  const p = (text) => `${project.id}: ${text}`

  check(p('editor, viewer, and admin can sign in'), true)

  // CRUD with Row Level Security
  const viewerInsert = await viewer.client
    .from('tenant_owned_records')
    .insert({ project_id: project.id, payload: 'viewer-write', owner_id: viewer.userId })
    .select('id')
  check(p('viewer cannot create a record'), Boolean(viewerInsert.error), 'the insert was accepted')

  const created = await editor.client
    .from('tenant_owned_records')
    .insert({ project_id: project.id, payload: `record-${run}`, owner_id: editor.userId })
    .select('id')
    .single()
  check(p('editor creates a record'), !created.error && Boolean(created.data?.id), describe(created.error))
  const recordId = created.data?.id
  if (recordId) cleanupRecords.push(recordId)

  const ownList = await editor.client.from('tenant_owned_records').select('id')
  check(p('editor sees the record it created'), Boolean(ownList.data?.some((row) => row.id === recordId)))
  const adminList = await admin.client.from('tenant_owned_records').select('id')
  check(p('another user does not see that record'), !adminList.data?.some((row) => row.id === recordId))
  const viewerList = await viewer.client.from('tenant_owned_records').select('id')
  check(p('viewer does not see it either'), !viewerList.data?.some((row) => row.id === recordId))

  if (recordId) {
    check(
      p('another user cannot update the record by id'),
      await writeWasBlocked(admin.client.from('tenant_owned_records').update({ payload: 'hijack' }).eq('id', recordId).select('id')),
    )
    check(
      p('another user cannot delete the record by id'),
      await writeWasBlocked(admin.client.from('tenant_owned_records').delete().eq('id', recordId).select('id')),
    )
    const updated = await editor.client.from('tenant_owned_records').update({ payload: 'edited' }).eq('id', recordId).select('id')
    check(p('editor updates its own record'), !updated.error && updated.data?.length === 1, describe(updated.error))
    const removed = await editor.client.from('tenant_owned_records').delete().eq('id', recordId).select('id')
    check(p('editor deletes its own record'), !removed.error && removed.data?.length === 1, describe(removed.error))
  }

  // Storage
  const editorFile = `${folder}/editor.txt`
  const adminFile = `${folder}/admin.txt`
  const body = (text) => Buffer.from(text)
  const from = (who) => who.client.storage.from(bucket)

  const up = await from(editor).upload(editorFile, body('v1'), { contentType: 'text/plain', upsert: false })
  check(p('editor uploads a new file'), !up.error, describe(up.error))
  cleanupPaths.push(editorFile)

  const again = await from(editor).upload(editorFile, body('again'), { contentType: 'text/plain', upsert: false })
  check(p('uploading an existing path without replace is refused'), Boolean(again.error))

  const viewerUpload = await from(viewer).upload(`${folder}/viewer.txt`, body('x'), { upsert: false })
  check(p('viewer cannot upload'), Boolean(viewerUpload.error))

  const viewerRead = await from(viewer).download(editorFile)
  check(p('viewer downloads the editor file'), !viewerRead.error && (await viewerRead.data.text()) === 'v1', describe(viewerRead.error))

  const listed = await from(viewer).list(folder)
  check(p('viewer lists the folder'), !listed.error && listed.data?.some((file) => file.name === 'editor.txt'))

  check(p('viewer cannot delete the file'), await writeWasBlocked(from(viewer).remove([editorFile])))

  const replaced = await from(editor).upload(editorFile, body('v2'), { contentType: 'text/plain', upsert: true })
  check(p('editor replaces its own file'), !replaced.error, describe(replaced.error))
  const afterReplace = await from(viewer).download(editorFile)
  check(p('the replacement changed the content'), !afterReplace.error && (await afterReplace.data.text()) === 'v2')

  const adminUp = await from(admin).upload(adminFile, body('by-admin'), { contentType: 'text/plain', upsert: false })
  check(p('admin uploads a file'), !adminUp.error, describe(adminUp.error))
  cleanupPaths.push(adminFile)
  check(p('editor cannot delete a file uploaded by another user'), await writeWasBlocked(from(editor).remove([adminFile])))
  const adminReplace = await from(admin).upload(editorFile, body('v3-by-admin'), { contentType: 'text/plain', upsert: true })
  check(p('admin replaces a file uploaded by another user'), !adminReplace.error, describe(adminReplace.error))

  const signed = await from(editor).createSignedUrl(editorFile, 60)
  check(p('editor creates a signed URL'), !signed.error && Boolean(signed.data?.signedUrl), describe(signed.error))
  if (signed.data?.signedUrl) {
    const response = await fetch(signed.data.signedUrl)
    check(p('the signed URL opens without any key'), response.ok && (await response.text()) === 'v3-by-admin', `HTTP ${response.status}`)
  }

  // Bucket members
  const members = await admin.client.from('storage_bucket_members').select('user_id,role').eq('bucket_id', bucket)
  check(p('admin sees the bucket members'), !members.error && (members.data?.length ?? 0) >= 3, describe(members.error))
  const ownRole = await admin.client
    .from('storage_bucket_members').update({ role: 'viewer' }).eq('bucket_id', bucket).eq('user_id', admin.userId).select('user_id')
  check(p('admin cannot change its own membership'), await writeWasBlocked(Promise.resolve(ownRole)))
  const promote = await admin.client
    .from('storage_bucket_members').update({ role: 'editor' }).eq('bucket_id', bucket).eq('user_id', viewer.userId).select('user_id')
  check(p('admin changes another member role'), !promote.error && promote.data?.length === 1, describe(promote.error))
  await admin.client
    .from('storage_bucket_members').update({ role: 'viewer' }).eq('bucket_id', bucket).eq('user_id', viewer.userId)
  check(
    p('editor cannot change member roles'),
    await writeWasBlocked(
      editor.client.from('storage_bucket_members').update({ role: 'admin' }).eq('bucket_id', bucket).eq('user_id', viewer.userId).select('user_id'),
    ),
  )

  // Someone with no membership
  const stranger = await nonMember(project)
  const strangerList = await from(stranger).list(folder)
  check(p('a non-member sees no files'), !strangerList.error && (strangerList.data?.length ?? 0) === 0, describe(strangerList.error))
  const strangerRead = await from(stranger).download(editorFile)
  check(p('a non-member cannot download'), Boolean(strangerRead.error))
  const strangerUpload = await from(stranger).upload(`${folder}/stranger.txt`, body('x'), { upsert: false })
  check(p('a non-member cannot upload'), Boolean(strangerUpload.error))

  // Public links need no key
  const publicLink = await fetch(`${project.url}/storage/v1/object/public/${bucket}/${folder}/none.txt`)
  check(p('a public link is not blocked by an API-key check'), [400, 404].includes(publicLink.status), `HTTP ${publicLink.status}`)

  // Tokens of this project against the other projects
  for (const other of projects.filter((candidate) => candidate.id !== project.id)) {
    const asEditor = await fetch(`${other.url}/rest/v1/tenant_owned_records?select=id`, {
      headers: { apikey: other.anonKey, authorization: `Bearer ${editor.token}` },
    })
    check(p(`its editor token is rejected by ${other.id}`), asEditor.status === 401, `HTTP ${asEditor.status}`)
    const asAnon = await fetch(`${other.url}/rest/v1/tenant_probe?select=project_id`, {
      headers: { apikey: project.anonKey, authorization: `Bearer ${project.anonKey}` },
    })
    check(p(`its anon key is rejected by ${other.id}`), asAnon.status === 401, `HTTP ${asAnon.status}`)
  }

  // Clean up what this run created
  for (const path of cleanupPaths) await from(admin).remove([path])
  for (const id of cleanupRecords) await editor.client.from('tenant_owned_records').delete().eq('id', id)
}

for (const project of projects) {
  try {
    await verifyProject(project)
  } catch (error) {
    failures += 1
    total += 1
    console.log(`FAIL: ${project.id}: ${error instanceof Error ? error.message : error}`)
  }
}

console.log(`\nProjects checked: ${projects.map((project) => project.id).join(', ')}`)
console.log(`${total - failures}/${total} checks passed`)
process.exit(failures === 0 ? 0 : 1)

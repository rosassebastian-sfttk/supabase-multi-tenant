#!/usr/bin/env node
/** Run the real Auth, RLS, Storage, and cross-project matrix with public SDK clients. */
import { createClient } from '@supabase/supabase-js'
import { randomBytes } from 'node:crypto'
import { listStackProjects } from './stack-projects.mjs'
import { createTestUsers, deleteTestUsers } from './ensure-test-users.mjs'
import { isPermissionError, sanitizeDiagnostic } from '../src/config-validation.mjs'
import { replaceExistingFile } from '../src/storage-operations.mjs'

let failures = 0
let total = 0

function check(name, condition, detail = '') {
  total += 1
  if (condition) {
    console.log(`PASS: ${sanitizeDiagnostic(name)}`)
  } else {
    failures += 1
    console.log(
      `FAIL: ${sanitizeDiagnostic(name)}${detail ? ` — ${sanitizeDiagnostic(detail)}` : ''}`
    )
  }
}

function newClient(project) {
  return createClient(project.url, project.anonKey, {
    auth: { persistSession: false, autoRefreshToken: false, detectSessionInUrl: false },
  })
}

async function signInAs(project, spec) {
  const client = newClient(project)
  const { data, error } = await client.auth.signInWithPassword({
    email: spec.email,
    password: spec.password,
  })
  if (error || !data.session)
    throw new Error(
      `${project.id}: sign-in as ${spec.key} failed: ${error?.message ?? 'no session returned'}`
    )
  return { client, userId: data.user.id, token: data.session.access_token, session: data.session }
}

async function deniedWrite(promise) {
  const { data, error } = await promise
  if (error) return isPermissionError(error)
  return Array.isArray(data) && data.length === 0
}

function isAuthRejection(error) {
  const status = Number(error?.status ?? error?.statusCode)
  return status === 400 || status === 401
}

async function verifyAuth(projects, testUsers) {
  const sharedSessions = new Map()
  const projectA = projects.find((project) => project.id === 'poc-a')
  const projectB = projects.find((project) => project.id === 'poc-b')

  for (const project of projects) {
    const spec = testUsers.usersByProject.get(project.id).find((user) => user.key === 'same-email')
    sharedSessions.set(project.id, await signInAs(project, spec))
    check(`${project.id}: same-email Auth account signs in`, true)
  }

  if (projectA && projectB) {
    const accountA = sharedSessions.get(projectA.id)
    const accountB = sharedSessions.get(projectB.id)
    check(
      'A and B assign different Auth user IDs to the same email',
      accountA.userId !== accountB.userId
    )
    const specA = testUsers.usersByProject
      .get(projectA.id)
      .find((user) => user.key === 'same-email')
    const clientB = newClient(projectB)
    const crossPassword = await clientB.auth.signInWithPassword({
      email: specA.email,
      password: specA.password,
    })
    check(
      'A same-email password cannot sign in to B',
      isAuthRejection(crossPassword.error) && !crossPassword.data.session,
      crossPassword.error?.message
    )

    await accountA.client.auth.signOut()
    const aAfterSignOut = await accountA.client.auth.getSession()
    const bAfterSignOut = await accountB.client.auth.getSession()
    check(
      'signing out of A clears only A session',
      !aAfterSignOut.data.session && Boolean(bAfterSignOut.data.session)
    )
  }

  return sharedSessions
}

async function verifyProject(project, projects, testUsers) {
  const specs = testUsers.usersByProject.get(project.id)
  const spec = (key) => specs.find((user) => user.key === key)
  const editor = await signInAs(project, spec('editor'))
  const viewer = await signInAs(project, spec('viewer'))
  const admin = await signInAs(project, spec('admin'))
  const service = testUsers.clients.get(project.id)
  const bucket = project.bucket
  const run = randomBytes(4).toString('hex')
  const folder = `verify-${run}`
  const cleanupPaths = []
  const cleanupRecords = []
  const p = (text) => `${project.id}: ${text}`

  try {
    check(p('editor, viewer, and bucket admin sign in'), true)

    const signupClient = newClient(project)
    const signupEmail = `signup-${project.id}-${testUsers.runId}@example.test`
    const signupPassword = randomBytes(20).toString('base64url')
    const signup = await signupClient.auth.signUp({ email: signupEmail, password: signupPassword })
    check(
      p('sign up creates an account through project Auth'),
      !signup.error && Boolean(signup.data.user)
    )
    if (signup.error || !signup.data.user)
      throw new Error(
        `${project.id}: sign up failed: ${signup.error?.message ?? 'no user returned'}`
      )
    testUsers.created.push({ project, userId: signup.data.user.id })

    const signupLogin = await signupClient.auth.signInWithPassword({
      email: signupEmail,
      password: signupPassword,
    })
    check(
      p('new account signs in through project Auth'),
      !signupLogin.error && Boolean(signupLogin.data.session)
    )
    if (signupLogin.error || !signupLogin.data.session)
      throw new Error(
        `${project.id}: sign-in after sign-up failed: ${signupLogin.error?.message ?? 'no session returned'}`
      )
    const signupOut = await signupClient.auth.signOut()
    const signupSession = await signupClient.auth.getSession()
    check(p('sign out clears the Auth session'), !signupOut.error && !signupSession.data.session)

    const viewerInsert = await viewer.client
      .from('tenant_owned_records')
      .insert({ project_id: project.id, payload: 'viewer-write', owner_id: viewer.userId })
      .select('id')
    check(p('viewer cannot create a record'), isPermissionError(viewerInsert.error))

    const created = await editor.client
      .from('tenant_owned_records')
      .insert({ project_id: project.id, payload: `record-${run}`, owner_id: editor.userId })
      .select('id')
      .single()
    check(
      p('editor creates a record'),
      !created.error && Boolean(created.data?.id),
      created.error?.message
    )
    const recordId = created.data?.id
    if (recordId) cleanupRecords.push(recordId)

    const ownList = await editor.client.from('tenant_owned_records').select('id')
    check(
      p('editor sees the record it created'),
      Boolean(ownList.data?.some((row) => row.id === recordId)),
      ownList.error?.message
    )
    const adminList = await admin.client.from('tenant_owned_records').select('id')
    check(
      p('another user cannot see the record'),
      !adminList.data?.some((row) => row.id === recordId),
      adminList.error?.message
    )
    const viewerList = await viewer.client.from('tenant_owned_records').select('id')
    check(
      p('viewer cannot see another user record'),
      !viewerList.data?.some((row) => row.id === recordId),
      viewerList.error?.message
    )

    if (recordId) {
      check(
        p('another user cannot update the record by ID'),
        await deniedWrite(
          admin.client
            .from('tenant_owned_records')
            .update({ payload: 'hijack' })
            .eq('id', recordId)
            .select('id')
        )
      )
      check(
        p('another user cannot delete the record by ID'),
        await deniedWrite(
          admin.client.from('tenant_owned_records').delete().eq('id', recordId).select('id')
        )
      )
      const updated = await editor.client
        .from('tenant_owned_records')
        .update({ payload: 'edited' })
        .eq('id', recordId)
        .select('id')
      check(
        p('editor updates its own record'),
        !updated.error && updated.data?.length === 1,
        updated.error?.message
      )
      const removed = await editor.client
        .from('tenant_owned_records')
        .delete()
        .eq('id', recordId)
        .select('id')
      check(
        p('editor deletes its own record'),
        !removed.error && removed.data?.length === 1,
        removed.error?.message
      )
    }

    const from = (who) => who.client.storage.from(bucket)
    const editorFile = `${folder}/editor.txt`
    const adminFile = `${folder}/admin.txt`

    const up = await from(editor).upload(editorFile, new Blob(['v1'], { type: 'text/plain' }), {
      contentType: 'text/plain',
    })
    check(p('editor uploads a new file'), !up.error, up.error?.message)
    if (!up.error) cleanupPaths.push(editorFile)
    const duplicate = await from(editor).upload(editorFile, new Blob(['again']), { upsert: false })
    const duplicateStatus = Number(duplicate.error?.statusCode ?? duplicate.error?.status)
    check(
      p('uploading an existing path without replace is refused'),
      Boolean(duplicate.error) && duplicateStatus >= 400 && duplicateStatus < 500,
      duplicate.error?.message
    )

    const viewerUpload = await from(viewer).upload(`${folder}/viewer.txt`, new Blob(['x']))
    check(
      p('viewer cannot upload'),
      isPermissionError(viewerUpload.error),
      viewerUpload.error?.message
    )
    const viewerReplace = await replaceExistingFile(
      from(viewer),
      editorFile,
      new Blob(['unauthorized'])
    )
    check(
      p('viewer cannot replace the editor file'),
      isPermissionError(viewerReplace.error),
      viewerReplace.error?.message
    )
    const viewerRead = await from(viewer).download(editorFile)
    check(
      p('viewer downloads the editor file'),
      !viewerRead.error && (await viewerRead.data.text()) === 'v1',
      viewerRead.error?.message
    )
    const listed = await from(viewer).list(folder)
    check(
      p('viewer lists files in the folder'),
      !listed.error && listed.data?.some((file) => file.name === 'editor.txt'),
      listed.error?.message
    )
    check(p('viewer cannot delete the file'), await deniedWrite(from(viewer).remove([editorFile])))

    const replaced = await replaceExistingFile(
      from(editor),
      editorFile,
      new Blob(['v2'], { type: 'text/plain' })
    )
    check(p('editor replaces its own file'), !replaced.error, replaced.error?.message)
    const afterReplace = await from(viewer).download(editorFile)
    check(
      p('replacement changed the file content'),
      !afterReplace.error && (await afterReplace.data.text()) === 'v2'
    )
    const missingReplace = await replaceExistingFile(
      from(editor),
      `${folder}/missing.txt`,
      new Blob(['unexpected'])
    )
    const afterMissingReplace = await from(editor).list(folder, { search: 'missing.txt' })
    const missingFileCreated =
      afterMissingReplace.data?.some((file) => file.name === 'missing.txt') ?? false
    check(
      p('replace refuses a missing file without creating it'),
      isPermissionError(missingReplace.error) && !missingFileCreated,
      missingReplace.error?.message
    )
    if (missingFileCreated) cleanupPaths.push(`${folder}/missing.txt`)

    const adminUp = await from(admin).upload(adminFile, new Blob(['by-admin']), { upsert: false })
    check(p('bucket admin uploads a file'), !adminUp.error, adminUp.error?.message)
    if (!adminUp.error) cleanupPaths.push(adminFile)
    check(
      p('editor cannot delete the admin file'),
      await deniedWrite(from(editor).remove([adminFile]))
    )
    const adminFileAfterDeniedDelete = await from(admin).download(adminFile)
    check(
      p('denied delete left the admin file unchanged'),
      !adminFileAfterDeniedDelete.error &&
        (await adminFileAfterDeniedDelete.data.text()) === 'by-admin'
    )

    const editorDeleteFile = `${folder}/editor-delete.txt`
    const editorDeleteUpload = await from(editor).upload(editorDeleteFile, new Blob(['delete-me']))
    check(
      p('editor uploads a file for the delete permission test'),
      !editorDeleteUpload.error,
      editorDeleteUpload.error?.message
    )
    if (!editorDeleteUpload.error) cleanupPaths.push(editorDeleteFile)
    const adminDelete = await from(admin).remove([editorDeleteFile])
    check(
      p('bucket admin deletes another member file'),
      !adminDelete.error && adminDelete.data?.length === 1,
      adminDelete.error?.message
    )
    if (!adminDelete.error && adminDelete.data?.length)
      cleanupPaths.splice(cleanupPaths.indexOf(editorDeleteFile), 1)

    const editorDelete = await from(editor).remove([editorFile])
    check(
      p('editor deletes its own file'),
      !editorDelete.error && editorDelete.data?.length === 1,
      editorDelete.error?.message
    )
    if (!editorDelete.error && editorDelete.data?.length)
      cleanupPaths.splice(cleanupPaths.indexOf(editorFile), 1)

    const editorAdminFile = `${folder}/editor-admin.txt`
    const editorAdminUpload = await from(editor).upload(
      editorAdminFile,
      new Blob(['owned-by-editor'])
    )
    check(
      p('editor uploads a file for the admin replacement test'),
      !editorAdminUpload.error,
      editorAdminUpload.error?.message
    )
    if (!editorAdminUpload.error) cleanupPaths.push(editorAdminFile)
    const adminReplace = await replaceExistingFile(
      from(admin),
      editorAdminFile,
      new Blob(['v3-by-admin'], { type: 'text/plain' })
    )
    check(
      p('bucket admin replaces another member file'),
      !adminReplace.error,
      adminReplace.error?.message
    )
    const afterAdminReplace = await from(viewer).download(editorAdminFile)
    check(
      p('admin replacement changed file content'),
      !afterAdminReplace.error && (await afterAdminReplace.data.text()) === 'v3-by-admin'
    )

    const signed = await from(editor).createSignedUrl(editorAdminFile, 60)
    check(
      p('editor creates a signed URL'),
      !signed.error && Boolean(signed.data?.signedUrl),
      signed.error?.message
    )
    if (signed.data?.signedUrl) {
      const response = await fetch(signed.data.signedUrl)
      check(
        p('signed URL downloads the current file'),
        response.ok && (await response.text()) === 'v3-by-admin',
        `HTTP ${response.status}`
      )
    }

    const members = await admin.client
      .from('storage_bucket_members')
      .select('user_id,role')
      .eq('bucket_id', bucket)
    check(
      p('bucket admin sees its members'),
      !members.error && (members.data?.length ?? 0) >= 3,
      members.error?.message
    )
    check(
      p('bucket admin cannot change its own membership'),
      await deniedWrite(
        admin.client
          .from('storage_bucket_members')
          .update({ role: 'viewer' })
          .eq('bucket_id', bucket)
          .eq('user_id', admin.userId)
          .select('user_id')
      )
    )
    const promote = await admin.client
      .from('storage_bucket_members')
      .update({ role: 'editor' })
      .eq('bucket_id', bucket)
      .eq('user_id', viewer.userId)
      .select('user_id')
    check(
      p('bucket admin changes another member role'),
      !promote.error && promote.data?.length === 1,
      promote.error?.message
    )
    if (!promote.error && promote.data?.length) {
      const restore = await admin.client
        .from('storage_bucket_members')
        .update({ role: 'viewer' })
        .eq('bucket_id', bucket)
        .eq('user_id', viewer.userId)
      check(p('bucket admin restores the member role'), !restore.error, restore.error?.message)
    }
    check(
      p('editor cannot change bucket member roles'),
      await deniedWrite(
        editor.client
          .from('storage_bucket_members')
          .update({ role: 'admin' })
          .eq('bucket_id', bucket)
          .eq('user_id', viewer.userId)
          .select('user_id')
      )
    )

    const stranger = await signInAs(project, spec('same-email'))
    const strangerList = await stranger.client.storage.from(bucket).list(folder)
    check(
      p('a user without bucket membership sees no files'),
      !strangerList.error && (strangerList.data?.length ?? 0) === 0,
      strangerList.error?.message
    )
    const strangerRead = await stranger.client.storage.from(bucket).download(editorFile)
    check(
      p('a user without bucket membership cannot download'),
      Boolean(strangerRead.error) && isPermissionError(strangerRead.error),
      strangerRead.error?.message
    )
    const strangerUpload = await stranger.client.storage
      .from(bucket)
      .upload(`${folder}/stranger.txt`, new Blob(['x']))
    check(
      p('a user without bucket membership cannot upload'),
      isPermissionError(strangerUpload.error),
      strangerUpload.error?.message
    )

    const publicLink = await fetch(
      `${project.url}/storage/v1/object/public/${bucket}/${folder}/missing.txt`
    )
    check(
      p('public object requests work without an API key'),
      [400, 404].includes(publicLink.status),
      `HTTP ${publicLink.status}`
    )

    for (const other of projects.filter((candidate) => candidate.id !== project.id)) {
      const asEditor = await fetch(`${other.url}/rest/v1/tenant_owned_records?select=id`, {
        headers: { apikey: other.anonKey, authorization: `Bearer ${editor.token}` },
      })
      check(
        p(`editor token is rejected by ${other.id}`),
        asEditor.status === 401,
        `HTTP ${asEditor.status}`
      )
      const asAnon = await fetch(`${other.url}/rest/v1/tenant_probe?select=project_id`, {
        headers: { apikey: project.anonKey, authorization: `Bearer ${project.anonKey}` },
      })
      check(
        p(`public key is rejected by ${other.id}`),
        asAnon.status === 401,
        `HTTP ${asAnon.status}`
      )
    }
  } finally {
    for (const path of cleanupPaths) {
      const { error } = await service.storage.from(bucket).remove([path])
      if (error) check(p(`cleanup removes ${path}`), false, error.message)
    }
    for (const id of cleanupRecords) {
      const { error } = await service.from('tenant_owned_records').delete().eq('id', id)
      if (error) check(p(`cleanup removes record ${id}`), false, error.message)
    }
  }
}

async function main() {
  const projects = listStackProjects()
  if (projects.length < 2) throw new Error('At least projects A and B must be ready.')

  const testUsers = await createTestUsers(projects, {
    password: process.env.APP_TEST_PASSWORD ?? randomBytes(24).toString('base64url'),
  })

  try {
    await verifyAuth(projects, testUsers)
    for (const project of projects) {
      try {
        await verifyProject(project, projects, testUsers)
      } catch (error) {
        check(
          `${project.id}: verification completed`,
          false,
          error instanceof Error ? error.message : error
        )
      }
    }
  } finally {
    try {
      await deleteTestUsers(testUsers)
      console.log('PASS: removed temporary test accounts')
    } catch (error) {
      check(
        'temporary test account cleanup completed',
        false,
        error instanceof Error ? error.message : error
      )
    }
  }

  console.log(`\nProjects checked: ${projects.map((project) => project.id).join(', ')}`)
  console.log(`${total - failures}/${total} checks passed`)
  process.exitCode = failures === 0 ? 0 : 1
}

main().catch((error) => {
  console.error(`FAIL: ${sanitizeDiagnostic(error instanceof Error ? error.message : error)}`)
  process.exitCode = 1
})

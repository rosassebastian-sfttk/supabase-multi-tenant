#!/usr/bin/env node
/**
 * Creates a fresh set of local test accounts without changing any existing user.
 * Service-role credentials are read from ignored local files and remain in this Node process.
 */
import { randomBytes } from 'node:crypto'
import { createClient } from '@supabase/supabase-js'
import { pathToFileURL } from 'node:url'
import { loadLocalServiceKey, listStackProjects } from './stack-projects.mjs'
import { sanitizeDiagnostic } from '../src/config-validation.mjs'

function adminClient(project) {
  return createClient(project.url, loadLocalServiceKey(project.id), {
    auth: { autoRefreshToken: false, persistSession: false, detectSessionInUrl: false },
  })
}

async function ensureBucket(client, bucketId) {
  const { data, error } = await client.storage.listBuckets()
  if (error) throw new Error(`Could not list buckets: ${error.message}`)
  if (data.some((bucket) => bucket.id === bucketId)) return

  const { error: createError } = await client.storage.createBucket(bucketId, { public: false })
  if (createError) throw new Error(`Could not create bucket ${bucketId}: ${createError.message}`)
}

async function createUser(client, project, spec, password) {
  const { data, error } = await client.auth.admin.createUser({
    email: spec.email,
    password: spec.password ?? password,
    email_confirm: true,
    role: spec.projectRole,
  })
  if (error)
    throw new Error(
      `Could not create a fresh ${spec.key} account for ${project.id}: ${error.message}`
    )
  return data.user
}

async function ensureMembership(client, project, userId, role) {
  const { error } = await client
    .from('storage_bucket_members')
    .insert({ bucket_id: project.bucket, user_id: userId, role })
  if (error)
    throw new Error(`Could not create the ${role} membership for ${project.id}: ${error.message}`)
}

export async function createTestUsers(projects, options = {}) {
  const runId = options.runId ?? randomBytes(5).toString('hex')
  const password = options.password ?? process.env.APP_TEST_PASSWORD
  if (typeof password !== 'string' || password.length < 12) {
    throw new Error('Set APP_TEST_PASSWORD to a test password of at least 12 characters.')
  }

  const usersByProject = new Map()
  const created = []
  const clients = new Map()

  try {
    for (const project of projects) {
      const client = adminClient(project)
      clients.set(project.id, client)
      await ensureBucket(client, project.bucket)

      const specs = [
        {
          key: 'editor',
          projectRole: 'editor',
          bucketRole: 'editor',
          email: `editor-${project.id}-${runId}@example.test`,
        },
        {
          key: 'viewer',
          projectRole: 'viewer',
          bucketRole: 'viewer',
          email: `viewer-${project.id}-${runId}@example.test`,
        },
        {
          key: 'admin',
          projectRole: 'editor',
          bucketRole: 'admin',
          email: `admin-${project.id}-${runId}@example.test`,
        },
        {
          key: 'same-email',
          projectRole: 'viewer',
          email: `same-email-${runId}@example.test`,
          password: `${password}-${project.id}`,
        },
      ]

      const users = []
      usersByProject.set(project.id, users)
      for (const spec of specs) {
        const user = await createUser(client, project, spec, password)
        created.push({ project, userId: user.id })
        if (spec.bucketRole) await ensureMembership(client, project, user.id, spec.bucketRole)
        users.push({ ...spec, userId: user.id, password: spec.password ?? password })
      }
    }
  } catch (error) {
    await Promise.allSettled(
      created.map(({ project, userId }) => clients.get(project.id).auth.admin.deleteUser(userId))
    )
    throw new Error(sanitizeDiagnostic(error instanceof Error ? error.message : error))
  }

  return { usersByProject, created, clients, runId }
}

export async function deleteTestUsers(testUsers) {
  const errors = []
  for (const { project, userId } of [...testUsers.created].reverse()) {
    const { error } = await testUsers.clients.get(project.id).auth.admin.deleteUser(userId)
    if (error) errors.push(`${project.id}: ${sanitizeDiagnostic(error.message)}`)
  }
  if (errors.length > 0)
    throw new Error(`Could not remove temporary test users: ${errors.join('; ')}`)
}

async function main() {
  const users = await createTestUsers(listStackProjects())
  console.log(`Created fresh test users for ${users.created.length / 4} project(s).`)
  console.log(`Password: the value set in APP_TEST_PASSWORD.`)
  for (const [projectId, specs] of users.usersByProject) {
    console.log(`${projectId}:`)
    for (const spec of specs) console.log(`  ${spec.key}: ${spec.email}`)
  }
  console.log(
    'The accounts are project-scoped. The same-email account uses a project-specific password.'
  )
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((error) => {
    console.error(sanitizeDiagnostic(error instanceof Error ? error.message : error))
    process.exitCode = 1
  })
}

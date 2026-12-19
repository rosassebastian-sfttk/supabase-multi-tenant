#!/usr/bin/env node
/**
 * Creates the persistent test users and the Storage bucket of every project in the stack.
 *
 * Uses each project's service_role key, so it runs on the local machine only; the keys are
 * kept in memory. The generated app/public/test-users.json contains emails, roles, and the
 * local test password (APP_TEST_PASSWORD, default "Password123!"), never a key.
 */
import { createClient } from '@supabase/supabase-js'
import { writeFile } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { listStackProjects } from './stack-projects.mjs'

const appDir = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const outPath = resolve(appDir, 'public', 'test-users.json')
const password = process.env.APP_TEST_PASSWORD || 'Password123!'
const PAGE_SIZE = 200

async function findUserByEmail(adminClient, email) {
  // listUsers is paginated (50 per page by default), so walk every page.
  for (let page = 1; ; page += 1) {
    const { data, error } = await adminClient.auth.admin.listUsers({ page, perPage: PAGE_SIZE })
    if (error) throw new Error(`Could not list users: ${error.message}`)
    const found = data.users.find((user) => user.email === email)
    if (found) return found
    if (data.users.length < PAGE_SIZE) return null
  }
}

async function ensureUser(adminClient, email, role) {
  const existing = await findUserByEmail(adminClient, email)
  if (existing) {
    // Reset the password and role so the documented values always work.
    const { error } = await adminClient.auth.admin.updateUserById(existing.id, { password, role })
    if (error) throw new Error(`Could not update ${email}: ${error.message}`)
    return existing
  }
  const { data, error } = await adminClient.auth.admin.createUser({
    email,
    password,
    email_confirm: true,
    role,
  })
  if (error) throw new Error(`Could not create ${email}: ${error.message}`)
  return data.user
}

async function ensureMembership(adminClient, bucketId, userId, role) {
  const { error } = await adminClient
    .from('storage_bucket_members')
    .upsert({ bucket_id: bucketId, user_id: userId, role }, { onConflict: 'bucket_id,user_id' })
  if (error) throw new Error(`Could not set the ${role} membership: ${error.message}`)
}

async function ensureBucket(adminClient, bucketId) {
  const { data: buckets, error } = await adminClient.storage.listBuckets()
  if (error) throw new Error(`Could not list buckets: ${error.message}`)
  if (buckets.some((bucket) => bucket.id === bucketId)) return
  const { error: createError } = await adminClient.storage.createBucket(bucketId, { public: false })
  if (createError) throw new Error(`Could not create bucket ${bucketId}: ${createError.message}`)
}

async function main() {
  const projects = listStackProjects({ withServiceKeys: true })
  const output = []

  for (const project of projects) {
    const adminClient = createClient(project.url, project.serviceKey, {
      auth: { autoRefreshToken: false, persistSession: false, detectSessionInUrl: false },
    })

    await ensureBucket(adminClient, project.bucket)

    const specs = [
      { key: 'editor', email: `editor-${project.id}@example.test`, role: 'editor', bucketRole: 'editor' },
      { key: 'viewer', email: `viewer-${project.id}@example.test`, role: 'viewer', bucketRole: 'viewer' },
      { key: 'admin', email: `admin-${project.id}@example.test`, role: 'editor', bucketRole: 'admin' },
    ]

    const users = []
    for (const spec of specs) {
      const user = await ensureUser(adminClient, spec.email, spec.role)
      await ensureMembership(adminClient, project.bucket, user.id, spec.bucketRole)
      users.push({
        key: spec.key,
        email: spec.email,
        projectRole: spec.role,
        bucketRole: spec.bucketRole,
        password,
      })
    }

    output.push({ id: project.id, label: project.name, bucket: project.bucket, users })
    console.log(`PASS: test users and bucket ${project.bucket} ready for ${project.id}`)
  }

  await writeFile(outPath, JSON.stringify(output, null, 2) + '\n', 'utf8')
  console.log(`Wrote ${outPath}`)
}

main().catch((error) => {
  console.error(error instanceof Error ? error.message : error)
  process.exit(1)
})

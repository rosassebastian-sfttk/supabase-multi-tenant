import test from 'node:test'
import assert from 'node:assert/strict'
import {
  isPermissionError,
  sanitizeDiagnostic,
  validateProjects,
} from '../src/config-validation.mjs'
import { replaceExistingFile } from '../src/storage-operations.mjs'

function legacyAnonKey() {
  const payload = Buffer.from(JSON.stringify({ role: 'anon' })).toString('base64url')
  return `eyJhbGciOiJIUzI1NiJ9.${payload}.signature`
}

function project(overrides = {}) {
  return {
    id: 'poc-a',
    label: 'Project A',
    url: 'http://poc-a.localhost:18000',
    anonKey: legacyAnonKey(),
    bucket: 'tenant-a-files',
    ...overrides,
  }
}

test('accepts legacy anon JWT and modern publishable keys', () => {
  assert.equal(validateProjects([project()])[0].id, 'poc-a')
  assert.equal(
    validateProjects([project({ anonKey: `sb_publishable_${'a'.repeat(30)}` })]).length,
    1
  )
})

test('rejects secret, service-role, and malformed keys', () => {
  for (const anonKey of ['sb_secret_fake-test-value', 'service_role', 'not-a-key']) {
    assert.throws(() => validateProjects([project({ anonKey })]), /public anon or publishable/)
  }
  const roleKey = Buffer.from(JSON.stringify({ role: 'service_role' })).toString('base64url')
  assert.throws(() =>
    validateProjects([project({ anonKey: `eyJhbGciOiJIUzI1NiJ9.${roleKey}.signature` })])
  )
})

test('rejects extra secret-shaped fields and unsafe origins', () => {
  assert.throws(() => validateProjects([project({ serviceKey: 'private' })]), /unsupported field/)
  assert.throws(() => validateProjects([project({ url: 'http://example.com' })]), /must use HTTPS/)
  assert.throws(
    () => validateProjects([project({ url: 'https://user:password@example.com' })]),
    /only the project origin/
  )
  assert.throws(
    () => validateProjects([project({ url: 'https://example.com/base/path' })]),
    /only the project origin/
  )
})

test('rejects duplicate project IDs and malformed configuration', () => {
  assert.throws(() => validateProjects([project(), project()]), /Duplicate project ID/)
  assert.throws(() => validateProjects([project({ id: '../poc-a' })]), /invalid ID/)
  assert.throws(() => validateProjects({}), /expected an array/)
})

test('recognizes permission failures and rejects unrelated server/network errors', () => {
  assert.equal(isPermissionError({ status: 403, message: 'blocked' }), true)
  assert.equal(isPermissionError({ status: 401, message: 'Invalid login credentials' }), false)
  assert.equal(isPermissionError({ status: 401, message: 'Unauthorized' }), false)
  assert.equal(
    isPermissionError({ statusCode: 400, message: 'new row violates row-level security policy' }),
    true
  )
  assert.equal(isPermissionError({ statusCode: 400, message: 'Object not found' }), true)
  assert.equal(isPermissionError({ code: '42501', message: 'permission denied' }), true)
  assert.equal(isPermissionError({ status: 503, message: 'service unavailable' }), false)
  assert.equal(isPermissionError({ name: 'TypeError', message: 'Failed to fetch' }), false)
})

test('sanitizes keys and tokens before displaying diagnostic text', () => {
  const token = `eyJhbGciOiJIUzI1NiJ9.${Buffer.from('{}').toString('base64url')}.signature`
  const output = sanitizeDiagnostic(
    `key=sb_secret_fake-test-value ${token} Bearer ${token} password=private`
  )
  assert.doesNotMatch(output, /sb_secret_|eyJ|private/)
  assert.match(output, /redacted/)
})

test('replace refuses a missing object without uploading it', async () => {
  let updated = false
  const storage = {
    list: async (folder, options) => {
      assert.equal(folder, 'folder')
      assert.equal(options.search, 'missing.txt')
      return { data: [], error: null }
    },
    update: async () => {
      updated = true
      return { data: { path: 'folder/missing.txt' }, error: null }
    },
  }
  const result = await replaceExistingFile(storage, 'folder/missing.txt', new Blob(['test']))
  assert.equal(isPermissionError(result.error), true)
  assert.equal(updated, false)
})

test('replace updates an object visible to the user', async () => {
  let updateCount = 0
  const storage = {
    list: async () => ({ data: [{ name: 'existing.txt' }], error: null }),
    update: async (path, file, options) => {
      updateCount += 1
      assert.equal(path, 'existing.txt')
      assert.equal(await file.text(), 'replacement')
      assert.equal(options.contentType, 'text/plain')
      return { data: { path }, error: null }
    },
  }
  const result = await replaceExistingFile(
    storage,
    'existing.txt',
    new Blob(['replacement'], { type: 'text/plain' })
  )
  assert.equal(result.error, null)
  assert.equal(updateCount, 1)
})

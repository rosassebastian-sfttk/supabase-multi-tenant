// Token Exchange: central session token + Project name -> 5-minute Project token carrying the Role.
import { createHmac, timingSafeEqual } from 'node:crypto'
import { createServer } from 'node:http'
import pg from 'pg'

const TTL_SECONDS = 300
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const ROLES = ['viewer', 'editor']
// Fixed list: the Project name from the request never picks a secret except by lookup here.
const SECRETS = {
  'poc-a': process.env.TENANT_A_JWT_SECRET,
  'poc-b': process.env.TENANT_B_JWT_SECRET,
}
for (const [name, secret] of Object.entries(SECRETS))
  if (!secret) throw new Error(`missing JWT secret for ${name}`)
const db = new pg.Pool({ connectionString: process.env.CONTROL_DB_URL, max: 4 })
// An idle connection lost to a database restart must not crash the process.
db.on('error', (error) => console.error(error.message))

const b64 = (value) => Buffer.from(JSON.stringify(value)).toString('base64url')
const sign = (body, secret) => createHmac('sha256', secret).update(body).digest('base64url')

function verifyCentral(token) {
  const [header, claims, signature, extra] = token.split('.')
  if (!signature || extra !== undefined) return null
  const expected = Buffer.from(sign(`${header}.${claims}`, process.env.IDENTITY_JWT_SECRET))
  const actual = Buffer.from(signature)
  if (expected.length !== actual.length || !timingSafeEqual(expected, actual)) return null
  try {
    const parsed = JSON.parse(Buffer.from(claims, 'base64url'))
    if (JSON.parse(Buffer.from(header, 'base64url')).alg !== 'HS256') return null
    const isMember = parsed.aud === 'authenticated' && parsed.role === 'authenticated'
    const isLive = parsed.exp > Date.now() / 1000
    if (!isMember || !isLive || !UUID.test(parsed.sub)) return null
    return parsed
  } catch {
    return null
  }
}

async function readBody(request) {
  let text = ''
  for await (const chunk of request) {
    text += chunk
    if (text.length > 4096) throw new Error('body too large')
  }
  return JSON.parse(text || '{}')
}

async function exchange(request) {
  const member = verifyCentral((request.headers.authorization ?? '').replace(/^Bearer /, ''))
  if (!member) return [401, { error: 'invalid or expired session' }]
  let project
  try {
    ;({ project } = await readBody(request))
  } catch {
    return [400, { error: 'invalid body' }]
  }
  if (typeof project !== 'string' || !Object.hasOwn(SECRETS, project))
    return [400, { error: 'unknown project' }]

  // Checked on every exchange, so a deleted, banned or revoked Member loses access at the next exchange.
  const { rows } = await db.query(
    `SELECT COALESCE(u.banned_until > now(), false) AS banned, m.role
       FROM auth.users u LEFT JOIN identity.memberships m ON m.member_id = u.id AND m.project = $2
      WHERE u.id = $1 AND u.deleted_at IS NULL`,
    [member.sub, project]
  )
  if (!rows[0]) return [401, { error: 'member no longer exists' }]
  if (rows[0].banned) return [403, { error: 'member is banned' }]
  const role = rows[0].role
  if (!ROLES.includes(role)) return [403, { error: 'no membership in this project' }]

  const now = Math.floor(Date.now() / 1000)
  const body = `${b64({ alg: 'HS256', typ: 'JWT' })}.${b64({ sub: member.sub, role, aud: 'authenticated', iat: now, exp: now + TTL_SECONDS })}`
  return [
    200,
    {
      access_token: `${body}.${sign(body, SECRETS[project])}`,
      token_type: 'bearer',
      expires_in: TTL_SECONDS,
    },
  ]
}

createServer(async (request, response) => {
  let result
  try {
    if (request.url === '/exchange/health') result = [200, { ok: true }]
    else if (request.method === 'POST' && request.url === '/exchange/v1/token')
      result = await exchange(request)
    else result = [404, { error: 'not found' }]
  } catch (error) {
    console.error(error.message)
    result = [500, { error: 'internal error' }]
  }
  response
    .writeHead(result[0], { 'content-type': 'application/json' })
    .end(JSON.stringify(result[1]))
}).listen(8080)

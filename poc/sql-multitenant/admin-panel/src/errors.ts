/**
 * Errors of the Admin API, with messages an administrator can act on.
 * The API answers `{ "error": { "code", "message" } }`; the panel maps the codes it documents.
 */

export type ApiErrorKind =
  | 'network'
  | 'invalid-credentials'
  | 'session'
  | 'origin'
  | 'csrf'
  | 'rate-limited'
  | 'conflict'
  | 'validation'
  | 'not-found'
  | 'catalog'
  | 'server'
  | 'unknown'

export class ApiError extends Error {
  readonly kind: ApiErrorKind
  readonly status: number
  readonly code: string

  constructor(kind: ApiErrorKind, status: number, code: string, message: string) {
    super(message)
    this.name = 'ApiError'
    this.kind = kind
    this.status = status
    this.code = code
  }
}

/** Thrown for any protected request when the administrator session is missing, expired, or revoked. */
export class SessionLostError extends ApiError {
  constructor(message = 'The administrator session is no longer valid. Sign in again.') {
    super('session', 401, 'unauthorized', message)
    this.name = 'SessionLostError'
  }
}

export function networkError(apiUrl: string): ApiError {
  return new ApiError(
    'network',
    0,
    'network_error',
    `Cannot reach the Admin API at ${apiUrl}. Check that it is running ("./scripts/admin-api.sh serve") and ` +
      "that this page's address is listed in ADMIN_API_ALLOWED_ORIGINS (the browser blocks the request otherwise).",
  )
}

interface Envelope {
  error?: { code?: unknown; message?: unknown }
}

/** Builds an `ApiError` from an HTTP error response */
export function errorFromResponse(status: number, body: unknown, context: { login?: boolean } = {}): ApiError {
  const envelope = (body && typeof body === 'object' ? (body as Envelope).error : undefined) ?? {}
  const code = typeof envelope.code === 'string' ? envelope.code : 'request_failed'
  const apiMessage = typeof envelope.message === 'string' ? envelope.message : ''

  if (status === 401) {
    if (context.login || code === 'invalid_credentials') {
      return new ApiError('invalid-credentials', 401, code, 'Username or password is incorrect.')
    }
    return new SessionLostError()
  }
  if (status === 403) {
    if (code === 'origin_forbidden') {
      return new ApiError(
        'origin',
        403,
        code,
        "The Admin API does not allow this page's address. Open the panel at http://127.0.0.1:5173, or add this " +
          'address to ADMIN_API_ALLOWED_ORIGINS and restart the API.',
      )
    }
    return new ApiError(
      'csrf',
      403,
      code,
      'The request was refused by the API\'s CSRF protection. Reload the page; if it keeps happening, sign in again.',
    )
  }
  if (status === 404) return new ApiError('not-found', 404, code, 'That project was not found.')
  if (status === 409) {
    return new ApiError('conflict', 409, code, 'This project ID is already used with a different name.')
  }
  if (status === 422) {
    return new ApiError(
      'validation',
      422,
      code,
      apiMessage && apiMessage !== 'Request validation failed.'
        ? apiMessage
        : 'The API rejected the request. Check the project ID and name.',
    )
  }
  if (status === 429) {
    return new ApiError('rate-limited', 429, code, 'Too many sign-in attempts. Wait about a minute and try again.')
  }
  if (status === 503) {
    return new ApiError(
      'catalog',
      503,
      code,
      'The project catalog is unavailable. Check the Admin API logs and the local stack, then try again.',
    )
  }
  if (status >= 500) {
    return new ApiError('server', status, code, 'The Admin API failed unexpectedly. Check its logs and try again.')
  }
  return new ApiError('unknown', status, code, apiMessage || `The request failed (HTTP ${status}).`)
}

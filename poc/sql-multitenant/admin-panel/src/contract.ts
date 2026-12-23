/**
 * Values taken from the committed OpenAPI contract (docs/admin-api.openapi.json), so the panel's
 * validation and types follow the API instead of repeating its numbers.
 */
import contract from '../../docs/admin-api.openapi.json'

interface SchemaProperty {
  pattern?: string
  maxLength?: number
  minLength?: number
  enum?: string[]
}

const schemas = contract.components.schemas as unknown as Record<
  string,
  { properties: Record<string, SchemaProperty> }
>

const createInput = schemas.CreateProjectInput.properties
const projectView = schemas.ProjectView.properties

export const PROJECT_ID_PATTERN = new RegExp(createInput.id.pattern as string)
export const PROJECT_ID_MAX_LENGTH = createInput.id.maxLength as number
export const PROJECT_NAME_MAX_LENGTH = createInput.name.maxLength as number
export const PROJECT_NAME_MIN_LENGTH = createInput.name.minLength as number
export const LOGIN_USERNAME_MAX_LENGTH = schemas.LoginInput.properties.username.maxLength as number
export const LOGIN_PASSWORD_MAX_LENGTH = schemas.LoginInput.properties.password.maxLength as number

export const PROJECT_STATES = projectView.state.enum as readonly string[]
export type ProjectState = 'queued' | 'provisioning' | 'verifying' | 'ready' | 'failed'

/** HttpOnly cookie that carries the administrator session */
export const SESSION_COOKIE_NAME = (
  contract.components.securitySchemes as unknown as Record<string, { name: string }>
).AdminSession.name

export const API_PATHS = Object.keys(contract.paths)

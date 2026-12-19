
import type { ProjectConfig, ProjectTestUsers } from './types'

let cachedProjects: ProjectConfig[] | null = null
let cachedTestUsers: ProjectTestUsers[] | null = null

function validateProjects(value: unknown): ProjectConfig[] {
  if (!Array.isArray(value)) {
    throw new Error('Invalid projects.json: expected an array')
  }

  const ids = new Set<string>()

  return value.map((item, index) => {
    if (!item || typeof item !== 'object') {
      throw new Error(`Invalid project at index ${index}`)
    }

    const project = item as Record<string, unknown>

    const required = ['id', 'label', 'url', 'anonKey', 'bucket']

    for (const field of required) {
      if (
        typeof project[field] !== 'string' ||
        !(project[field] as string).trim()
      ) {
        throw new Error(
          `Project at index ${index}: missing or invalid ${field}`
        )
      }
    }

    const id = project.id as string

    if (ids.has(id)) {
      throw new Error(`Duplicate project ID: ${id}`)
    }

    ids.add(id)

    let url: URL

    try {
      url = new URL(project.url as string)
    } catch {
      throw new Error(`Invalid URL for project ${id}`)
    }

    if (!['http:', 'https:'].includes(url.protocol)) {
      throw new Error(`Unsupported protocol for project ${id}`)
    }

    return {
      id,
      label: project.label as string,
      url: url.origin,
      anonKey: project.anonKey as string,
      bucket: project.bucket as string,
    }
  })
}

export async function loadProjects(): Promise<ProjectConfig[]> {
  if (cachedProjects) return cachedProjects

  const response = await fetch('/projects.json', {
    cache: 'no-store',
  })

  if (!response.ok) {
    throw new Error(
      `Could not load /projects.json (HTTP ${response.status}). Run "npm run config" first.`
    )
  }

  const json: unknown = await response.json()

  cachedProjects = validateProjects(json)

  return cachedProjects
}

export async function loadTestUsers(): Promise<ProjectTestUsers[]> {
  if (cachedTestUsers) return cachedTestUsers

  try {
    const response = await fetch('/test-users.json', {
      cache: 'no-store',
    })

    if (!response.ok) {
      cachedTestUsers = []
      return cachedTestUsers
    }

    cachedTestUsers = await response.json() as ProjectTestUsers[]
  } catch {
    cachedTestUsers = []
  }

  return cachedTestUsers
}

export function getProjectById(
  projects: ProjectConfig[],
  id: string
): ProjectConfig | undefined {
  return projects.find(project => project.id === id)
}

export function getTestUsersForProject(
  testUsers: ProjectTestUsers[],
  projectId: string
): ProjectTestUsers | undefined {
  return testUsers.find(project => project.id === projectId)
}

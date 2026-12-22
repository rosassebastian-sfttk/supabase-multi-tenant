import type { ProjectConfig } from './types'
import { validateProjects } from './config-validation.mjs'

let cachedProjects: ProjectConfig[] | null = null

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

import type { ProjectConfig } from './types'

let cachedProjects: ProjectConfig[] | null = null

export async function loadProjects(): Promise<ProjectConfig[]> {
  if (cachedProjects) return cachedProjects

  const response = await fetch('/projects.json')
  if (!response.ok) {
    throw new Error(
      `Could not load /projects.json (HTTP ${response.status}). Run "npm run config" first.`
    )
  }
  cachedProjects = (await response.json()) as ProjectConfig[]
  return cachedProjects
}

export function getProjectById(projects: ProjectConfig[], id: string): ProjectConfig | undefined {
  return projects.find((project) => project.id === id)
}

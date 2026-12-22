#!/usr/bin/env node
/**
 * Generates app/public/projects.json: the projects that exist in the stack.
 *
 * The list comes from ../scripts/export_public_projects.py, which reads the base projects
 * A and B (.env.dev) and the `ready` projects of the local catalog (.projects/). The file
 * contains only public data (id, name, URL, anon key, bucket). It never contains a
 * service_role key, a JWT secret, or a database credential.
 */
import { mkdir, rm, writeFile } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { listStackProjects } from './stack-projects.mjs'
import { validateProjects } from '../src/config-validation.mjs'

const appDir = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const outPath = resolve(appDir, 'public', 'projects.json')

async function main() {
  const stackProjects = listStackProjects()
  if (stackProjects.length === 0) {
    console.error('The stack reported no ready projects.')
    process.exit(1)
  }

  const projects = stackProjects.map((project) => ({
    id: project.id,
    label: project.name,
    url: project.url,
    anonKey: project.anonKey,
    bucket: project.bucket,
  }))
  validateProjects(projects)

  await mkdir(dirname(outPath), { recursive: true })
  await rm(resolve(appDir, 'public', 'test-users.json'), { force: true })
  await writeFile(outPath, JSON.stringify(projects, null, 2) + '\n', 'utf8')
  console.log(
    `Wrote ${outPath} with ${projects.length} project(s): ${projects.map((p) => p.id).join(', ')}`
  )
}

main().catch((error) => {
  console.error(error instanceof Error ? error.message : error)
  process.exit(1)
})

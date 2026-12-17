#!/usr/bin/env node
/**
 * Generates app/public/projects.json from the root .env.dev and tenants.json.
 * This keeps the browser app free of secret keys while exposing only the
 * publishable (anon) keys and project metadata needed at runtime.
 */
import { readFile, writeFile, mkdir } from 'node:fs/promises'
import { resolve, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = dirname(fileURLToPath(import.meta.url))
const projectDir = resolve(__dirname, '..', '..')
const appDir = resolve(__dirname, '..')
const outPath = resolve(appDir, 'public', 'projects.json')

function parseEnv(source) {
  return Object.fromEntries(
    source
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter((line) => line && !line.startsWith('#'))
      .map((line) => {
        const separator = line.indexOf('=')
        return separator < 0 ? null : [line.slice(0, separator), line.slice(separator + 1)]
      })
      .filter(Boolean)
  )
}

async function main() {
  const envPath = resolve(projectDir, '.env.dev')
  const tenantsPath = resolve(projectDir, 'tenants.json')

  let envSource
  try {
    envSource = await readFile(envPath, 'utf8')
  } catch (error) {
    console.error(`Could not read ${envPath}. Run "python3 scripts/init_full_env.py" first.`)
    process.exit(1)
  }

  const env = parseEnv(envSource)
  const tenants = JSON.parse(await readFile(tenantsPath, 'utf8')).tenants
  const apiPort = env.API_GW_PORT || '18000'

  const projects = tenants.map((tenant) => {
    const suffix = tenant.suffix
    return {
      id: tenant.id,
      label: `Project ${suffix}`,
      url: `http://${tenant.id}.localhost:${apiPort}`,
      anonKey: env[`TENANT_${suffix}_ANON_KEY`],
      bucket: tenant.bucket,
    }
  })

  for (const project of projects) {
    if (!project.anonKey) {
      console.error(`Missing TENANT_${project.id.toUpperCase().replace('POC-', '')}_ANON_KEY in .env.dev`)
      process.exit(1)
    }
  }

  await mkdir(dirname(outPath), { recursive: true })
  await writeFile(outPath, JSON.stringify(projects, null, 2) + '\n', 'utf8')
  console.log(`Wrote ${outPath} with ${projects.length} project(s).`)
}

main().catch((error) => {
  console.error(error)
  process.exit(1)
})

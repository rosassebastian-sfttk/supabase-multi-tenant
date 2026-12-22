import './style.css'
import { loadProjects } from './config'
import { initUI } from './ui'

async function main() {
  try {
    const projects = await loadProjects()
    if (projects.length === 0) {
      document.body.innerHTML = `
        <main style="padding:2rem">
          <h1>No projects configured</h1>
          <p>Run <code>npm run config</code> to generate projects.json from .env.dev.</p>
        </main>
      `
      return
    }
    initUI(projects)
  } catch (error) {
    document.body.innerHTML = `
      <main style="padding:2rem">
        <h1>Failed to start</h1>
        <pre>${error instanceof Error ? error.message : String(error)}</pre>
      </main>
    `
  }
}

main()

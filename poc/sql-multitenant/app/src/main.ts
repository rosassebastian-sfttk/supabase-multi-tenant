import './style.css'
import { loadProjects, loadTestUsers } from './config'
import { initUI } from './ui'

async function main() {
  try {
    const [projects, testUsers] = await Promise.all([loadProjects(), loadTestUsers()])
    if (projects.length === 0) {
      document.body.innerHTML = `
        <main style="padding:2rem">
          <h1>No projects configured</h1>
          <p>Run <code>npm run config</code> to generate projects.json from .env.dev.</p>
        </main>
      `
      return
    }
    initUI(projects, testUsers)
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

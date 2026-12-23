import { defineConfig, loadEnv, type Plugin } from 'vite'

/**
 * Content-Security-Policy for the built panel (dev keeps Vite's own scripts working).
 * The panel only talks to the Admin API and, for the optional "Check project API" button,
 * to the local project gateway on *.localhost.
 */
function contentSecurityPolicy(apiUrl: string): Plugin {
  return {
    name: 'panel-csp',
    apply: 'build',
    transformIndexHtml(html) {
      const policy = [
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        `connect-src 'self' ${new URL(apiUrl).origin} http://*.localhost:*`,
        "base-uri 'none'",
        "form-action 'none'",
      ].join('; ')
      return html.replace('<head>', `<head>\n    <meta http-equiv="Content-Security-Policy" content="${policy}" />`)
    },
  }
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const apiUrl = env.VITE_ADMIN_API_URL || 'http://127.0.0.1:18040'
  return {
    plugins: [contentSecurityPolicy(apiUrl)],
    server: {
      // The Admin API accepts exactly http://127.0.0.1:5173 by default (CORS, Origin check, and a
      // SameSite=Strict cookie that only the same host receives), so the panel must be served there.
      host: '127.0.0.1',
      port: 5173,
      strictPort: true,
      // docs/admin-api.openapi.json (the API contract) lives outside this folder.
      fs: { allow: ['..'] },
    },
    preview: { host: '127.0.0.1', port: 5173, strictPort: true },
    build: { outDir: 'dist', sourcemap: false },
  }
})

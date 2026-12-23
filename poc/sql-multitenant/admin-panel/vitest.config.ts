import { defineConfig } from 'vitest/config'

export default defineConfig({
  test: {
    environment: 'jsdom',
    include: ['tests/**/*.test.ts'],
    testTimeout: 30000,
    server: { deps: { inline: [] } },
  },
  server: { fs: { allow: ['..'] } },
})

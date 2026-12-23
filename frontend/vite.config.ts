import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { execSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { UNKNOWN_GIT_SHA } from './src/lib/sentryConfig.ts'

const require = createRequire(import.meta.url)
const appVersion = require('./package.json').version

// This sentinel must stay in sync with sentryConfig.ts's UNKNOWN_GIT_SHA: it
// decides whether the Sentry release is version-only or version+sha.
let gitSha: string = UNKNOWN_GIT_SHA
try {
  // Minimal, fixed environment (no inherited, potentially writeable PATH
  // entries): only the standard fixed system directories are searched.
  // SonarCloud S4036.
  gitSha = execSync('git rev-parse --short HEAD', {
    stdio: ['ignore', 'pipe', 'ignore'],
    env: { PATH: '/usr/bin:/bin:/usr/local/bin' },
  })
    .toString()
    .trim() || UNKNOWN_GIT_SHA
} catch {
  gitSha = UNKNOWN_GIT_SHA
}

// Backend the dev/preview server proxies to. Defaults to the local viewer;
// QA runs point it at a viewer on another port (TP_API_PROXY=http://localhost:5601).
const apiTarget = process.env.TP_API_PROXY || 'http://localhost:5556'
const wsTarget = apiTarget.replace(/^http/, 'ws')

// Injected as compile-time globals so the Sentry release can follow the
// backend convention: trading-platform-frontend@<version>+<git-sha>
export default defineConfig({
  plugins: [react(), tailwindcss()],
  define: {
    __APP_VERSION__: JSON.stringify(appVersion),
    __GIT_SHA__: JSON.stringify(gitSha),
  },
  server: {
    port: 3000,
    proxy: {
      '/api': {
        target: apiTarget,
        changeOrigin: true,
      },
      '/ws': {
        target: wsTarget,
        ws: true,
      },
    },
  },
})

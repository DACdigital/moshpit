import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

// MOSHPIT_API sets the backend the dev server proxies /v1 to.
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const target = env.MOSHPIT_API || process.env.MOSHPIT_API || 'http://127.0.0.1:8765'
  return {
    plugins: [react()],
    base: './',
    // The API refuses a write whose Origin is not its own, so the dev proxy sends the target as the Origin, but only
    // when the browser's Origin is this dev server's own. A foreign Origin is passed on as it is, and the API refuses it.
    server: {
      proxy: {
        '/v1': {
          target,
          changeOrigin: true,
          configure: (proxy) => {
            proxy.on('proxyReq', (proxyReq, req) => {
              const origin = req.headers.origin
              if (origin && origin === `http://${req.headers.host}`) proxyReq.setHeader('origin', new URL(target).origin)
            })
          },
        },
      },
    },
    build: { outDir: 'dist', sourcemap: false },
  }
})

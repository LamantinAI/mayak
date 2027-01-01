import { appendFileSync } from 'node:fs'
import { defineConfig, type ProxyOptions, type ViteDevServer, type PreviewServer } from 'vite'
import react from '@vitejs/plugin-react'
import operations from './operations.json' with { type: 'json' }

const live = Object.keys(operations).length > 0
const api = process.env.WEB_API
const prefix = /^\/api(?=\/|\?|$)/
const proxy: Record<string, ProxyOptions> | undefined = live && api ? {
  [prefix.source]: {
    target: api, changeOrigin: true,
    configure(proxy) {
      const file = process.env.WEB_RECEIPTS
      if (file) proxy.on('proxyRes', (response, req) => {
        const nonce = req.headers['x-web-probe']
        if (!nonce) return
        const url = new URL(req.url!, api)
        appendFileSync(file, JSON.stringify([nonce, req.method, url.pathname,
          response.statusCode, response.headers['x-request-id']]) + '\n')
      })
    },
    rewrite: (path: string) => path.replace(prefix, '') || '/',
  },
} : undefined

// Keep the API namespace out of SPA fallback, even in a static build.
function protect(server: ViteDevServer | PreviewServer) {
  if (live && !api) throw new Error('Set WEB_API to a running test service')
  server.middlewares.use((req, res, next) => {
    // Reserve asset URLs for Vite's normal file and transform handlers. Its SPA
    // fallback also treats */* as HTML, including script and stylesheet requests.
    if (req.url?.startsWith('/assets/')) {
      req.headers.accept = req.headers.accept?.includes('text/css') ? 'text/css' : 'application/octet-stream'
    }
    if (live || !prefix.test(req.url ?? '')) return next()
    res.writeHead(404, { 'Content-Type': 'application/json' }).end('{"error":"No API configured"}')
  })
}

export default defineConfig({
  plugins: [react(), {
    name: 'reserve-api', configureServer: protect,
    configurePreviewServer: protect,
  }],
  server: { host: '127.0.0.1', strictPort: true, proxy },
  preview: { host: '127.0.0.1', strictPort: true, proxy },
})

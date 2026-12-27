import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'
import { localCliAuthPlugin } from './local-cli-auth.mjs'
import { createVerifiedBackendAgent } from './verified-backend-agent.mjs'

// https://vitejs.dev/config/
export default defineConfig(({ mode }) => {
  const backendAgent = mode === 'local-cli'
    ? createVerifiedBackendAgent(process.env.FINAGENT_LOCAL_BACKEND_SECRET)
    : undefined
  return ({
  plugins: [react(), ...(mode === 'local-cli' ? [localCliAuthPlugin(__dirname)] : [])],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    host: mode === 'local-cli' ? '127.0.0.1' : undefined,
    port: 5173,
    strictPort: mode === 'local-cli',
    cors: mode === 'local-cli' ? false : undefined,
    headers: mode === 'local-cli'
      ? { 'Content-Security-Policy': "frame-ancestors 'none'", 'X-Frame-Options': 'DENY' }
      : undefined,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        agent: backendAgent,
      },
      '/health': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        agent: backendAgent,
      },
      '/ws': {
        target: 'ws://127.0.0.1:8000',
        ws: true,
        agent: backendAgent,
      },
    },
  },
  })
})

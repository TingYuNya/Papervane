import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const apiTarget = process.env.VITE_API_PROXY_TARGET ?? 'http://localhost:8000'

export default defineConfig({
  envDir: process.env.VITE_LOCAL_PREVIEW === 'true' ? false : '../..',
  plugins: [react()],
  build: {
    license: { fileName: 'licenses/THIRD_PARTY_LICENSES.md' },
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            {
              name: 'vendor-react',
              test: /node_modules[\\/](react|react-dom|scheduler|react-router|react-router-dom)[\\/]/,
              priority: 40,
            },
            {
              name: 'vendor-motion',
              test: /node_modules[\\/](motion|motion-dom|motion-utils|framer-motion)[\\/]/,
              priority: 30,
            },
            {
              name: 'vendor-base-ui',
              test: /node_modules[\\/](@base-ui|@floating-ui|tabbable|use-sync-external-store)[\\/]/,
              priority: 20,
            },
          ],
        },
      },
    },
  },
  server: {
    proxy: {
      '/api': apiTarget,
      '/health': apiTarget,
    },
  },
})

import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

// 接口由后端提供。开发时先运行 papervane demo web。
const api = 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [react()],
  build: { license: { fileName: 'licenses/THIRD_PARTY_LICENSES.md' } },
  server: {
    proxy: { '/api': { target: api, headers: { origin: api } } },
  },
  test: { environment: 'jsdom', setupFiles: './src/test/setup.ts' },
})

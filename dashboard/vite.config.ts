import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// base '/mgr-dash/' matches the nginx location + Flask route prefix, so all asset URLs
// resolve correctly behind the proxy. outDir lands the build inside the Python package so
// shiv bundles it (per pyproject [tool.setuptools.package-data]).
export default defineConfig({
  plugins: [vue()],
  base: '/mgr-dash/',
  build: {
    outDir: '../src/_5etools_mgr/web/static',
    emptyOutDir: true,
  },
  server: {
    // `npm run dev` proxies the API to a locally-running `5etools-mgr serve`.
    proxy: { '/mgr-api': 'http://127.0.0.1:8000' },
  },
})

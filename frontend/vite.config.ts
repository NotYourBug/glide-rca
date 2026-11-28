import { defineConfig } from 'vitest/config';

export default defineConfig({
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/api/v1': { target: process.env.GLIDE_API_ORIGIN ?? 'http://127.0.0.1:18080', changeOrigin: true },
    },
  },
  test: { environment: 'jsdom', include: ['src/tests/**/*.test.tsx'] },
});

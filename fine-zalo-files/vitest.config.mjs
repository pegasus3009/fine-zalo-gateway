import { defineConfig } from 'vitest/config';
export default defineConfig({ test: { include: ['fine-zalo-files/*.test.mjs', 'src/*.test.mjs'], environment: 'node' } });
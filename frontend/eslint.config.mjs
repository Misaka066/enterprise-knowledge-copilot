import { defineConfig, globalIgnores } from 'eslint/config';
import nextVitals from 'eslint-config-next/core-web-vitals';

export default defineConfig([
  ...nextVitals,
  globalIgnores(['.next/**', 'node_modules/**', 'scripts/**']),
  {
    rules: {
      // 本轮不启用 React Compiler，也不重写现有异步初始化与范围隔离机制。
      // 保留 rules-of-hooks / exhaustive-deps；另行改造时再开启这两项新规则。
      'react-hooks/refs': 'off',
      'react-hooks/set-state-in-effect': 'off',
      'no-restricted-imports': ['error', {
        paths: [
          { name: '@/lib/api/client', message: 'Import a domain module, transport, or shared types directly.' },
          { name: '@/lib/api/domains', message: 'Import the owning domain module directly.' },
        ],
      }],
    },
  },
]);

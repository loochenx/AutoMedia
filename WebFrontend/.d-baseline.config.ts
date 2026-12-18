import {defineConfig} from '@playwright/test';
export default defineConfig({ testDir:'./e2e', testMatch:'ux-release-journeys.spec.ts', retries:0,
 timeout:16000, expect:{timeout:3000}, workers:2, use:{baseURL:'http://127.0.0.1:4259',trace:'off',viewport:{width:390,height:844}},
 webServer:{command:'npm run build && npm run preview -- --host 127.0.0.1 --port 4259 --strictPort',url:'http://127.0.0.1:4259',reuseExistingServer:false},
});

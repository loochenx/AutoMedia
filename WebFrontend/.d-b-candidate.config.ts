import {defineConfig} from '@playwright/test';
export default defineConfig({ testDir:'./e2e', testMatch:'ux-release-journeys.spec.ts', retries:0,
 timeout:17000, expect:{timeout:5000}, workers:1, use:{baseURL:'http://127.0.0.1:4259',trace:'off',viewport:{width:390,height:844}},
 webServer:{command:'node ./node_modules/vite/bin/vite.js preview --outDir /private/tmp/automedia-ux62-decisions-20261218/WebFrontend/dist --host 127.0.0.1 --port 4259 --strictPort',url:'http://127.0.0.1:4259',reuseExistingServer:false},
});

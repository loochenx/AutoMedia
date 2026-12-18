import { defineConfig } from "@playwright/test";
export default defineConfig({ testDir:"./e2e", workers:3, fullyParallel:true, testMatch:["layout-measurement.local.spec.ts","layout-rhythm.spec.ts"], use:{baseURL:"http://127.0.0.1:4262",trace:"off"}, webServer:{command:"npm run preview -- --host 127.0.0.1 --port 4262 --strictPort",url:"http://127.0.0.1:4262",reuseExistingServer:false} });

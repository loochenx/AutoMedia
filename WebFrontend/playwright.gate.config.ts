import { defineConfig } from "@playwright/test";
import standard from "./playwright.config";

// Keep the full suite and projects from the standard config. CI serves the same
// compiled UI through the current Go binary, not Vite or an installed NAS.
const port = Number(process.env.AUTOMEDIA_E2E_PORT || 4173);
if (!Number.isInteger(port) || port < 1 || port > 65535) throw Error("Invalid fixture port");
const origin = "http://127.0.0.1:" + port;
export default defineConfig({
  ...standard,
  forbidOnly: true,
  metadata: {testedRevision: process.env.GITHUB_SHA ?? "local"},
  use: { ...standard.use, baseURL:origin, serviceWorkers:"block",
    proxy:{server:"http://127.0.0.1:9",bypass:"127.0.0.1,localhost"},
  },
  projects: [...(standard.projects ?? []), {name:"go-process",testDir:"./ci-browser",testMatch:["remember.spec.ts","jobs-history.spec.ts"]}],
  webServer: {command:"node ci-browser/serve.mjs",url:origin+"/readyz",reuseExistingServer:false,
    gracefulShutdown:{signal:"SIGTERM",timeout:10000}},
});

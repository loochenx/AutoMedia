import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "./e2e",
  // Playwright 一见到 CI 环境变量就把 worker 降到 1，于是 51 个测试在 CI 上排成
  // 一队跑了 1.7 分钟，而 dev server 只花了 2.2 秒起来——那 100 秒全是白排的队。
  // runner 是双核，就开两个。
  workers: process.env.CI ? 2 : 4,
  use: {
    baseURL: "http://127.0.0.1:4173",
    trace: "retain-on-failure",
  },
  projects: [
    { name: "desktop", testIgnore: "mobile-layout.spec.ts", use: { ...devices["Desktop Chrome"], browserName: "chromium", viewport: { width: 1440, height: 900 } } },
    { name: "tablet", testIgnore: "mobile-layout.spec.ts", use: { ...devices["Desktop Chrome"], browserName: "chromium", viewport: { width: 1024, height: 768 } } },
    { name: "mobile", testIgnore: "mobile-layout.spec.ts", use: { ...devices["iPhone 13"], browserName: "chromium", viewport: { width: 390, height: 844 } } },
    { name: "webkit-mobile", testIgnore: "mobile-layout.spec.ts", use: { ...devices["iPhone 13"], browserName: "webkit", launchOptions: { executablePath: process.env.MEDIAAUTO_WEBKIT_EXECUTABLE } } },
    { name: "layout-chromium", testMatch: "mobile-layout.spec.ts", use: { browserName: "chromium" } },
    { name: "layout-webkit", testMatch: "mobile-layout.spec.ts", use: { browserName: "webkit", launchOptions: { executablePath: process.env.MEDIAAUTO_WEBKIT_EXECUTABLE } } },
  ],
  // 跑构建产物，不跑 dev server。dev server 每来一个请求就现编一次，多个 worker
  // 一起打它，编译本身成了瓶颈；preview 只是把 dist 里的静态文件发出去，几乎不
  // 占 CPU，worker 才真的并行得起来。顺带测的也从「开发时长什么样」变成了「发出
  // 去的那一份长什么样」。
  webServer: {
    command: "npm run build && npm run preview -- --host 127.0.0.1 --port 4173",
    url: "http://127.0.0.1:4173",
    reuseExistingServer: true,
  },
});

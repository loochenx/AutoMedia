import { expect, test } from "@playwright/test";

test.beforeEach(async ({ page }) => {
  await page.route("**/api/v7/events", route => route.fulfill({ status: 204 }));
});

test("v7 网页手动检查，飞牛升级后核对运行版本", async ({ page }) => {
  let version = "v7.0.4";
  const posts: string[] = [];
  const base = "/api/v1/system/updates";
  await page.route("**/api/v1/**", route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (path.startsWith(base) && req.method() !== "GET") posts.push(path);
    const status = { available: true, connected: true, updateMode: "nas", suiteVersion: version };
    const json = path.endsWith("/auth/session") ? { authenticated: true, csrfToken: "test" }
      : path === base ? status : path === base + "/check" ? {
        ...status, checkedAt: "2026-12-29T12:00:00Z", targetVersion: "v7.0.5",
        nasVersionState: version === "v7.0.5" ? "current" : "available",
      } : { items: [] };
    return route.fulfill({ json });
  });
  await page.goto("/system/updates");
  await expect(page.getByText("运行版本 v7.0.4")).toBeVisible();
  await expect(page.getByText(/未发现更新|已是最新|更新设置/)).toHaveCount(0);
  expect(posts).toEqual([]);
  await page.getByRole("button", { name: "检查更新" }).click();
  await expect(page.getByText("发现新版本 v7.0.5")).toBeVisible();
  await expect(page.getByRole("region", { name: "升级步骤" })).toContainText("检查更新");
  await expect(page.getByRole("button", { name: "复制镜像地址" })).toBeVisible();
  await expect(page.getByRole("link", { name: "查看在途任务" })).toHaveAttribute("href", "/jobs");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  version = "v7.0.5";
  await page.getByRole("button", { name: "刷新运行版本" }).click();
  await expect(page.getByText("运行版本 v7.0.5")).toBeVisible();
  await expect(page.getByRole("region", { name: "升级步骤" })).toHaveCount(0);
  await page.getByRole("button", { name: "检查更新" }).click();
  await expect(page.getByText("未发现更新")).toBeVisible();
  expect(posts).toEqual([base + "/check", base + "/check"]);
});

for (const method of ["web", "backend"] as const) {
  test(`v7 ${method} 更新必须确认并核对目标版本`, async ({ page }) => {
    const calls: string[] = [];
    const planToken = "a".repeat(64);
    const base = "/api/v1/system/updates";
    const version = "v7.1.0";
    let ready = false;
    const current = { available: true, connected: true, updateMode: "nas", suiteVersion: "v7.0.4", nativeImageVersion: "v7.0.4" };
    await page.route("**/readyz", route => route.fulfill({ json: { ready: true, suiteVersion: ready ? version : current.suiteVersion } }));
    await page.route("**/api/v1/**", route => {
      const req = route.request();
      const path = new URL(req.url()).pathname;
      if (path.endsWith("/auth/session")) return route.fulfill({ json: { authenticated: true, csrfToken: "test" } });
      if (path === base + "/check") return route.fulfill({ json: {
        ...current, planToken, nasVersionState: "available", targetVersion: version, checkedAt: "2026-12-29T12:00:00Z",
        components: [{ id: "automedia", name: "AutoMedia", method, canUpdate: true, currentVersion: current.suiteVersion }],
      } });
      if (path === base + "/run") {
        expect(req.method()).toBe("POST");
        expect(req.postDataJSON()).toEqual({ services: ["automedia"], planToken });
        calls.push(path);
        return method === "backend" ? route.fulfill({ status: 202, json: { status: "accepted", targetVersion: version } })
          : route.fulfill({ json: { ...current, suiteVersion: version } });
      }
      return route.fulfill({ json: path === base ? current : { items: [] } });
    });
    await page.goto("/system/updates");
    await page.getByRole("button", { name: "检查更新" }).click();
    const install = page.getByRole("button", { name: method === "web" ? "安装网页更新" : "安装并重启应用" });
    await install.click();
    await page.getByRole("button", { name: "取消", exact: true }).click();
    expect(calls).toEqual([]);
    await install.click();
    await page.getByRole("button", { name: "确认安装" }).click();
    if (method === "backend") {
      await expect(page.getByText(/正在等待在途任务/)).toBeVisible();
      await expect(page.getByText(/已更新至/)).toHaveCount(0);
      ready = true;
    }
    await expect(page.getByText("已更新至 v7.1.0")).toBeVisible();
    await expect(page.getByText(/基础镜像 v7.0.4/)).toBeVisible();
    await expect(page.getByRole("button", { name: "刷新页面" })).toBeVisible();
    expect(calls).toEqual([base + "/run"]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  });
}

test("HTTP NAS 页面可检查更新、保存策略和安装组件更新", async ({ page, baseURL }) => {
  const origin = "http://automedia.test";
  // Serve the built app on a real non-secure origin instead of trusted localhost.
  await page.route(`${origin}/**`, async route => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/v7/events") return route.fulfill({ status: 204 });
    await route.fulfill({ response: await route.fetch({ url: new URL(url.pathname + url.search, baseURL).href }) });
  });
  const identifiers: string[] = [];
  const operations: string[] = [];
  let automatic = true;
  let suiteAutomatic = false;
  const policyTargets: string[] = [];
  let run: { id: string; phase: string; services: string[]; startedAt: string } | null = null;
  let operation = "check";
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/v1/auth/session") {
      await route.fulfill({ json: { authenticated: true, csrfToken: "test" } }); return;
    }
    const action = path.match(/\/system\/updates\/(check|run|policy)$/)?.[1];
    if (action) {
      const id = route.request().headers()["x-update-request-id"];
      expect(id).toMatch(/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
      expect(route.request().headers()["x-csrf-token"]).toBe("test");
      expect(route.request().method()).toBe(action === "policy" ? "PUT" : "POST");
      identifiers.push(id); operations.push(action);
      operation = action === "run" ? "update" : action;
      if (action === "policy") {
        const policy = route.request().postDataJSON();
        policyTargets.push(policy.target || 'pansou');
        if (policy.target === 'suite') {
          suiteAutomatic = policy.automatic;
        }
        else automatic = policy.automatic;
      }
      run = { id, phase: "succeeded", services: action === "run" ? ["pansou"] : [], startedAt: new Date().toISOString() };
      await route.fulfill({ status: 202, json: { requestId: id } }); return;
    }
    if (path.endsWith("/resolve")) {
      await route.fulfill({ json: { requestId: run?.id, state: "finished", operation, run } }); return;
    }
    await route.fulfill({ json: path === "/api/v1/system/updates" ? {
      available: true, connected: true, automatic, suiteAutomatic, run,
      runDetails: run ? { runId: run.id, phase: run.phase, operation, updatedAt: run.startedAt } : null,
      components: [{ id: "pansou", name: "PanSou", currentVersion: "v1.0.0", latestVersion: "v1.0.1", canUpdate: true, updateAvailable: true }],
    } : { items: [], missingIds: [] } });
  });
  await page.goto(`${origin}/manage/updates`);
  expect(await page.evaluate(() => isSecureContext)).toBe(false);
  expect(await page.evaluate(() => typeof crypto.randomUUID)).toBe("undefined");
  await page.getByRole("button", { name: "检查更新" }).click();
  await expect(page.getByText("检查已结束，结果时间未知")).toBeVisible();
  await expect(page.getByRole("button", { name: "检查更新" })).toHaveAttribute("aria-busy", "false");
  await page.getByText("更新设置", { exact: true }).click();
  await expect(page.getByRole("heading", { name: "自动更新" })).toBeVisible();
  const suite = page.getByRole("switch", { name: "自建套件" });
  await suite.click();
  await expect(suite).toBeChecked();
  await expect(suite).toBeEnabled();
  const policy = page.getByRole("switch", { name: "PanSou" });
  await policy.click();
  await expect(policy).not.toBeChecked();
  await expect(policy).toBeEnabled();
  await expect(suite).toBeChecked();
  await expect(page.getByRole("combobox", { name: "自建套件更新通道" })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.getByRole("button", { name: "安装组件更新" }).click();
  await expect(page.getByRole("heading", { name: "更新完成" })).toBeVisible();
  expect(operations).toEqual(["check", "policy", "policy", "run"]);
  expect(policyTargets).toEqual(['suite', 'pansou']);
  expect(new Set(identifiers).size).toBe(4);
  await expect(page.locator(".action-notice.error")).toHaveCount(0);
});

test("安装组件更新排除已退役的组件并只提交一次，刷新后继续显示交接进度", async ({ page }, testInfo) => {
  let posts = 0;
  let phase: string | null = null;
  const startedAt = new Date().toISOString();
  const id = "10000000-0000-0000-0000-000000000001";
  await page.route("**/api/v1/**", async route => {
    const { pathname } = new URL(route.request().url());
    let body: unknown = {};
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    else if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    else if (pathname === "/api/v1/system/updates/run") {
      posts++;
      expect(route.request().headers()["x-csrf-token"]).toBe("test");
      expect(route.request().postDataJSON()).toEqual({ services: ["automedia", "pansou"] });
      phase = "handing_over";
      await route.fulfill({ status: 202, json: { requestId: id } });
      return;
    } else if (pathname === "/api/v1/system/updates") body = {
      available: true, automatic: true, intervalHours: 24,
      suiteVersion: "v4.0.0", targetVersion: "v4.0.1",
      components: [
        { id: "automedia", name: "AutoMedia", currentVersion: "v4.0.0", latestVersion: "v4.0.1", source: "docker.io/loochenx/automedia@sha256:" + "c".repeat(64), canUpdate: true, updateAvailable: true },
        { id: "pansou", name: "PanSou", currentVersion: "Tag latest · 构建 2026-10-08", latestVersion: "Tag latest · 构建 2026-10-10", source: "ghcr.io/fish2018/pansou-web:latest", canUpdate: true, updateAvailable: true },
        { id: "drivemby-agent", name: "Drivemby Agent", currentVersion: "v0.3.5", latestVersion: "v0.3.6", source: "official", canUpdate: true, updateAvailable: true },
        ...["drivemby-size-relay", "update-controller"].map(id => ({ id, name: id, currentVersion: "a".repeat(40), latestVersion: "b".repeat(40), source: "private immutable release", canUpdate: true, updateAvailable: true })),
      ],
      run: phase ? { id, services: ["automedia", "pansou"], phase, startedAt, message: "服务正在重启" } : null,
    };
    await route.fulfill({ json: body });
  });
  await page.goto("/manage/updates");
  await expect(page.getByRole("heading", { name: "自建套件" })).toBeVisible();
  await expect(page.getByText("v4.0.0 → v4.0.1")).toHaveCount(1);
  await expect(page.getByText("v0.3.5 → v0.3.6")).toHaveCount(0);
  await expect(page.getByText("Drivemby Agent", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Tag latest · 构建 2026-10-08 → Tag latest · 构建 2026-10-10")).toBeVisible();
  await expect(page.locator("body")).not.toContainText("a".repeat(40));
  await expect(page.locator("body")).not.toContainText("sha256:");
  await expect(page.getByRole("button", { name: "检查更新" })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("system-updates-ready.png"), fullPage: true });
  // Pause browser timers: the accepted request must fetch progress immediately,
  // without waiting for the next polling interval.
  await page.clock.install();
  await page.clock.pauseAt(new Date(Date.now() + 10_000));
  const progress = page.waitForResponse(response => response.url().endsWith("/api/v1/system/updates"));
  await page.getByRole("button", { name: "安装组件更新" }).click();
  await progress;
  await page.clock.runFor(100);
  await expect(page.getByRole("heading", { name: "交接控制器" })).toBeVisible();
  await expect(page.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  await page.clock.resume();
  await page.reload();
  await expect(page.getByRole("heading", { name: "交接控制器" })).toBeVisible();
  await expect(page.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  expect(posts).toBe(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("system-updates.png"), fullPage: true });
});

test("刷新期间会话接口断线，仅显示本地进度并在恢复后重新验证会话", async ({ page }) => {
  let offline = false;
  let completed = false;
  let posts = 0;
  let phase: string | null = null;
  const id = "10000000-0000-0000-0000-000000000002";
  const startedAt = new Date().toISOString();
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (offline && ["/api/v1/auth/session", "/api/v1/system/updates"].includes(path)) {
      await route.abort("connectionrefused");
      return;
    }
    if (path === "/api/v1/auth/session") {
      await route.fulfill({ json: { authenticated: true, csrfToken: "test" } });
      return;
    }
    if (path === "/api/v1/system/updates/run") {
      posts += 1;
      phase = "backing_up";
      await route.fulfill({ status: 202, json: { requestId: id } });
      return;
    }
    if (path === "/api/v1/system/updates") {
      await route.fulfill({ json: {
        available: true, connected: true, suiteVersion: completed ? "v4.0.18" : "v4.0.17", targetVersion: "v4.0.18",
        components: ["automedia", "drivemby-size-relay", "update-controller"].map(service => ({ id: service, name: service, currentVersion: completed ? "v4.0.18" : "v4.0.17", latestVersion: "v4.0.18", canUpdate: true, updateAvailable: !completed })),
        run: phase ? { id, services: ["automedia"], phase: completed ? "succeeded" : phase, startedAt } : null,
      } });
      return;
    }
    await route.fulfill({ json: {} });
  });
  await page.goto("/manage/updates");
  await page.getByRole("button", { name: "安装组件更新" }).click();
  await expect(page.getByRole("heading", { name: "准备更新" })).toBeVisible();
  offline = true;
  await page.reload();
  await expect(page.getByRole("heading", { name: "正在重新连接" })).toBeVisible();
  await expect(page.getByText("最后进度：准备更新")).toBeVisible();
  await expect(page.getByRole("button", { name: "安装组件更新" })).toHaveCount(0);
  await expect(page.getByLabel("密码", { exact: true })).toHaveCount(0);
  offline = false;
  completed = true;
  await expect(page.getByRole("heading", { name: "更新完成" })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByRole("button", { name: "安装组件更新" })).toHaveCount(0);
  expect(posts).toBe(1);
});

test("会话明确失效时清除缓存并回到登录，不开放更新界面", async ({ page }) => {
  let protectedReads = 0;
  await page.addInitScript(() => localStorage.setItem("automedia.update-run.v1", JSON.stringify({ run: {
    id: "10000000-0000-0000-0000-000000000003", services: ["automedia"], phase: "backing_up", startedAt: new Date().toISOString(),
  }, operation: "update" })));
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/v1/system/updates") protectedReads += 1;
    await route.fulfill({ json: path === "/api/v1/auth/session" ? { authenticated: false } : {} });
  });
  await page.goto("/manage/updates");
  await expect(page.getByLabel("密码", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "正在重新连接" })).toHaveCount(0);
  expect(await page.evaluate(() => localStorage.getItem("automedia.update-run.v1"))).toBe("");
  expect(protectedReads).toBe(0);
});

test("320px 下失败原因、当前版本及历史恢复结果可读", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 320, height: 740 });
  const id = "10000000-0000-0000-0000-000000000004";
  const startedAt = new Date().toISOString();
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    const body = path === "/api/v1/auth/session" ? { authenticated: true, csrfToken: "test" } : path === "/api/v1/system/updates" ? {
      available: false, connected: true, reason: "恢复未完成", suiteVersion: null, targetVersion: "v4.0.19",
      components: [
        ...["automedia", "drivemby-size-relay", "update-controller"].map((service, index) => ({ id: service, name: service, currentVersion: index ? "v4.0.18" : "v4.0.19", latestVersion: "v4.0.19", canUpdate: true, updateAvailable: true })),
        { id: "pansou", name: "PanSou", currentVersion: "Tag latest · 构建 2026-10-08", latestVersion: "Tag latest · 构建 2026-10-10", canUpdate: false, reason: "镜像套件不完整或不兼容，请重新检查。" },
      ],
      run: { id, phase: "failed", services: ["automedia", "drivemby-size-relay", "update-controller"], startedAt, finishedAt: startedAt,
        steps: [{ service: "automedia", state: "recovered", message: "沿用当前数据" }, { service: "drivemby-size-relay", state: "recovered", message: "沿用当前数据" }] },
      runDetails: { runId: id, operation: "update", phase: "failed", updatedAt: startedAt, failure: { code: "verification_failed", message: "更新验证失败，请检查更新日志。", phase: "backing_up", stage: "hold_probe", service: "automedia" } },
    } : {};
    await route.fulfill({ json: body });
  });
  await page.goto("/manage/updates");
  await expect(page.getByRole("heading", { name: "更新失败" })).toBeVisible();
  await expect(page.getByText("失败阶段：验证恢复镜像")).toBeVisible();
  await expect(page.getByText("版本未统一")).toHaveCount(0);
  await expect(page.getByText("已恢复组件沿用当前数据。")).toHaveCount(1);
  await expect(page.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  await page.getByText("更新设置", { exact: true }).click();
  await expect(page.getByRole("heading", { name: "自动更新" })).toBeVisible();
  await expect(page.getByRole("switch", { name: "PanSou" })).toBeDisabled();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("system-updates-320.png"), fullPage: true });
});

test("系统分区按访问意图预取更新页面，打开时复用状态", async ({ page }) => {
  await page.clock.setFixedTime(new Date());
  let reads = 0;
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/v1/system/updates") reads += 1;
    await route.fulfill({ json: path === "/api/v1/auth/session" ? { authenticated: true, csrfToken: "test" }
      : path === "/api/v1/system/updates" ? { available: true, connected: true, components: [] } : {} });
  });
  await page.goto("/manage");
  const link = page.getByRole("navigation", { name: "系统分区" }).getByRole("link", { name: "更新", exact: true });
  expect(reads).toBe(0);
  await link.focus();
  await expect.poll(() => reads).toBe(1);
  await link.click();
  await expect(page.getByRole("button", { name: "检查更新" })).toBeVisible();
  expect(reads).toBe(1);
});

test("提交断线后刷新仍能确认原请求，未送达时允许手动重试", async ({ page }) => {
  await page.addInitScript(() => {
    Reflect.deleteProperty(AbortSignal, "timeout");
    Reflect.deleteProperty(AbortSignal, "any");
  });
  let submitted = 0;
  let intent = '';
  let resolveUnknown = false;
  await page.route('**/api/v1/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/v1/auth/session') {
      await route.fulfill({ json: { authenticated: true, csrfToken: 'test' } }); return;
    }
    if ([ '/api/v1/system/updates/run', '/api/v1/system/updates/check', '/api/v1/system/updates/policy' ].includes(path)) {
      expect(path).toBe('/api/v1/system/updates/run');
      submitted++;
      intent = route.request().headers()['x-update-request-id'];
      expect(intent).toMatch(/^[a-f0-9-]{36}$/);
      await route.abort('connectionfailed'); return;
    }
    if (path.endsWith('/resolve')) {
      expect(route.request().method()).toBe('POST');
      expect(route.request().headers()['x-csrf-token']).toBe('test');
      expect(path).toContain(intent);
      if (!resolveUnknown) {
        await route.fulfill({ status: 503, json: { detail: '执行器正在重连' } }); return;
      }
      await route.fulfill({ json: { requestId: intent, state: submitted === 1 ? 'not_received' : 'unconfirmed' } }); return;
    }
    await route.fulfill({ json: path === '/api/v1/system/updates' ? {
      available: true, connected: true, components: [{ id: 'pansou', name: 'PanSou', currentVersion: 'v1.0.0', latestVersion: 'v1.0.1', canUpdate: true, updateAvailable: true }],
    } : {} });
  });
  await page.goto('/manage/updates');
  await page.getByRole('button', { name: '安装组件更新' }).click();
  await expect(page.getByText('提交结果待确认，正在重连。')).toBeVisible();
  const firstIntent = intent;
  await page.reload();
  await expect(page.getByRole('button', { name: '安装组件更新' })).toBeDisabled();
  await page.getByRole('button', { name: '重新连接' }).hover();
  await page.mouse.down();
  resolveUnknown = true;
  await expect(page.getByText('请求未送达，请重试。')).toBeVisible();
  await page.mouse.up();
  await expect(page.getByRole('button', { name: '安装组件更新' })).toBeEnabled();
  expect(submitted).toBe(1);
  await page.getByRole('button', { name: '安装组件更新' }).click();
  await expect.poll(() => submitted).toBe(2);
  expect(intent).not.toBe(firstIntent);
  await expect(page.getByText('未能确认请求结果，请核对当前更新记录。')).toBeVisible();
  await expect(page.getByRole('button', { name: '安装组件更新' })).toBeEnabled();
});


test("检查更新发现镜像新版时，提供飞牛步骤和对应的正式镜像", async ({ page }) => {
  const checkedAt = new Date().toISOString();
  const revision = "a".repeat(40);
  let checkId: string | undefined;
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/updates/run")) throw new Error("检查更新不得触发安装");
    if (path.endsWith("/updates/check")) {
      expect(route.request().method()).toBe("POST");
      checkId = route.request().headers()["x-update-request-id"];
      await route.fulfill({ status: 202, json: { requestId: checkId } });
      return;
    }
    const target = checkId ? "v4.0.54" : "v4.0.53";
    await route.fulfill({ json: path.endsWith("/auth/session") ? { authenticated: true, csrfToken: "test" }
      : path.endsWith("/system/updates") ? { available: true, connected: true, planToken: null,
        suiteVersion: "v4.0.53", targetVersion: target, checkedAt,
        components: [{ id: "automedia", name: "AutoMedia", currentVersion: "v4.0.53", latestVersion: target,
          method: "nas", canUpdate: false, updateAvailable: false, reason: "此版本需到飞牛更新镜像" }],
        nasMigration: { state: "succeeded", stage: "complete", targetVersion: "v4.0.53", targetRevision: revision,
          updatedAt: checkedAt, holdImage: `docker.io/loochenx/automedia:hold-${revision}`,
          pendingMigrations: ["v118_retire_size_relay_jobs"], tasks: 0, jobs: 0, blockers: {} },
        run: checkId ? { id: checkId, phase: "succeeded", services: [], startedAt: checkedAt } : null,
        runDetails: checkId ? { runId: checkId, operation: "check", phase: "succeeded", updatedAt: checkedAt } : null }
      : { items: [] } });
  });
  await page.goto("/manage/updates");
  await expect(page.getByText("未发现更新", { exact: true })).toBeVisible();
  await expect(page.getByRole("status").locator("time")).toHaveAttribute("datetime", checkedAt);
  const receipt = page.getByText("已核对 1 项迁移。");
  await expect(receipt).toBeHidden();
  const settings = page.getByText("更新设置", { exact: true });
  await settings.click();
  await expect(receipt).toBeVisible();
  await settings.click();
  await page.getByRole("button", { name: "检查更新" }).click();
  await expect(page.getByText("需在飞牛更新")).toBeVisible();
  await expect(page.getByRole("link", { name: "查看飞牛升级步骤" })).toHaveAttribute("href", /#飞牛镜像升级$/);
  await expect(page.getByRole("button", { name: "检查更新" })).toBeEnabled();
  await expect(page.getByRole("button", { name: /安装组件更新|安装网页更新|安装并重启应用/ })).toHaveCount(0);
  await expect(page.getByText("新镜像启动时会自动核对数据库并执行所需迁移。")).toBeVisible();
  await page.getByText("目标镜像", { exact: true }).click();
  await expect(page.getByText("docker.io/loochenx/automedia:v4.0.54", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "更新完成" })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("预览从网页更新变为后台重启时，须再次手动提交", async ({ page }) => {
  const web = "a".repeat(64), backend = "b".repeat(64);
  const submissions: string[] = [];
  let accepted = "";
  await page.route("**/api/v1/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/updates/run")) {
      submissions.push(route.request().postDataJSON().planToken);
      if (submissions.length === 1) {
        await route.fulfill({ status: 409, json: { detail: "更新内容已变化，请核对新的安装预览后再更新。" } });
      } else {
        accepted = route.request().headers()["x-update-request-id"];
        await route.fulfill({ status: 202, json: { requestId: accepted } });
      }
      return;
    }
    if (accepted) {
      const run = { id: accepted, phase: "succeeded", services: ["automedia"], startedAt: new Date().toISOString() };
      if (path.endsWith(`/requests/${accepted}/resolve`)) {
        return route.fulfill({ json: { requestId: accepted, operation: "update", state: "finished", run } });
      }
      if (path.endsWith("/system/updates")) {
        return route.fulfill({ json: { available: true, connected: true, run, components: [],
          runDetails: { runId: accepted, phase: run.phase, operation: "update", updatedAt: run.startedAt } } });
      }
    }
    const changed = submissions.length > 0;
    await route.fulfill({ json: path.endsWith("/auth/session") ? { authenticated: true, csrfToken: "test" }
      : path.endsWith("/system/updates") ? { available: true, connected: true, planToken: changed ? backend : web,
        components: [{ id: "automedia", name: "AutoMedia", currentVersion: "v4.0.44", latestVersion: "v4.0.45",
          method: changed ? "backend" : "web", canUpdate: true, updateAvailable: true }] }
      : { items: [] } });
  });
  await page.goto("/manage/updates");
  const install = page.getByRole("button", { name: /安装网页更新|安装并重启应用/ });
  const preview = page.getByRole("region", { name: "安装预览" });
  await expect(page.getByRole("button", { name: "检查更新", exact: true })).toHaveCount(0);
  await expect(preview).toContainText("后台任务继续运行");
  await expect(install).toHaveAccessibleDescription(/后台任务继续运行/);
  await install.click();
  await expect(page.getByText("更新内容已变化，请核对新的安装预览后再更新。")).toBeVisible();
  await expect(preview).toContainText("重启 AutoMedia");
  expect(submissions).toEqual([web]);
  await install.click();
  await expect(page.getByRole("heading", { name: "更新完成" })).toBeVisible();
  expect(submissions).toEqual([web, backend]);
});

test("旧检查注明实际时间，主动重查前不声称实时最新，再次进入不重提", async ({ page }) => {
  const previous = "2026-12-24T13:25:39Z";
  const recent = "2026-12-24T14:43:11Z";
  let requested: string | null = null;
  let phase = "queued";
  const posts: string[] = [];
  await page.route("**/api/v1/**", async route => {
    const r = route.request(), path = new URL(r.url()).pathname;
    // Resolve is a receipt lookup (POST by API contract), never an install or a second check.
    if (requested && path === `/api/v1/system/updates/requests/${requested}/resolve`) {
      expect(r.method()).toBe("POST");
      return route.fulfill({ json: { requestId: requested, state: phase === "succeeded" ? "finished" : "accepted",
        operation: "check", run: { id: requested, phase, services: [], startedAt: recent } } });
    }
    if (r.method() === "POST") {
      posts.push(path);
      expect(path).toBe("/api/v1/system/updates/check");
      requested = r.headers()["x-update-request-id"];
      return route.fulfill({ status: 202, json: { requestId: requested } });
    }
    if (path.endsWith("/auth/session")) return route.fulfill({ json: { authenticated: true, csrfToken: "test" } });
    if (!path.endsWith("/system/updates")) return route.fulfill({ json: { items: [] } });
    const done = !!requested && phase === "succeeded";
    const id = requested || "10000000-0000-0000-0000-000000000019";
    const current = "v6.3.13", target = done ? "v6.4.0" : current, at = done ? recent : previous;
    return route.fulfill({ json: { available: true, connected: true, checkedAt: at, suiteVersion: current, targetVersion: target,
      nativeImageVersion: current, components: [{ id: "automedia", name: "AutoMedia", method: "nas", currentVersion: current,
        latestVersion: target, canUpdate: false, updateAvailable: false }],
      run: { id, phase: requested ? phase : "succeeded", services: [], startedAt: at },
      runDetails: { runId: id, operation: "check", phase: requested ? phase : "succeeded", updatedAt: at } } });
  });
  await page.goto("/system/updates");
  const stamp = page.getByRole("status").locator("time");
  await expect(stamp).toHaveAttribute("datetime", previous);
  await expect(page.getByText("未发现更新", { exact: true })).toBeVisible();
  expect(posts).toEqual([]);
  await page.getByRole("button", { name: "检查更新" }).click();
  await expect(page.getByText("检查中", { exact: true })).toBeVisible();
  await expect(page.getByText("未发现更新", { exact: true })).toHaveCount(0);
  await expect(stamp).toHaveAttribute("datetime", previous);
  phase = "succeeded";
  await expect(page.getByText("需在飞牛更新", { exact: true })).toBeVisible();
  await expect(stamp).toHaveAttribute("datetime", recent);
  await page.reload();
  await expect(stamp).toHaveAttribute("datetime", recent);
  await expect(page.getByText("需在飞牛更新", { exact: true })).toBeVisible();
  expect(posts).toEqual(["/api/v1/system/updates/check"]);
});

// Actual compiled route chunk, not an API error. The original URL stays
// unavailable even in the next document, modeling the WebKit trace where it
// remained negatively cached and was never fetched a second time.
async function updatesChunkFault(page: import("@playwright/test").Page, allowAlternate:()=>boolean, holdAlternate?:()=>Promise<void>) {
  const attempts:URL[]=[];
  const writes:string[]=[];
  let documents=0, updateReads=0;
  page.on("request", req=>{
    if(req.resourceType()==="document" && req.isNavigationRequest())documents++;
    if(req.method()!=="GET" && req.url().includes("/api/v1/"))writes.push(req.method());
  });
  await page.route("**/api/v1/**", route=>{
    const path=new URL(route.request().url()).pathname;
    if(path==="/api/v1/system/updates") updateReads++;
    const json=path.endsWith("/auth/session")?{authenticated:true,csrfToken:"fixture"}
      :path==="/api/v1/system/updates"?{available:true,connected:true,updateMode:"nas",suiteVersion:"v7.4.1"}
      :path==="/api/v1/library/options"?[]:path==="/api/v1/library"?{items:[],nextCursor:null,total:0}:{items:[]};
    return route.fulfill({json});
  });
  await page.route(/\/assets\/SystemUpdatesPage-[\w-]{8}\.js(?:\?.*)?$/, async route=>{
    const asset=new URL(route.request().url());
    attempts.push(asset);
    if(asset.searchParams.has("am_retry")){
      await holdAlternate?.();
      if(allowAlternate())return route.continue();
    }
    return route.fulfill({status:525,contentType:"text/plain",body:"fixture: static asset unavailable"});
  });
  return {attempts,writes,documents:()=>documents,updateReads:()=>updateReads};
}
function assertSameChunk(attempts:URL[], alternateCount:number) {
  expect(attempts.length).toBeGreaterThanOrEqual(1+alternateCount);
  const first=attempts[0];
  expect(first.search).toBe("");
  expect(attempts.every(asset=>asset.origin===first.origin && asset.pathname===first.pathname)).toBe(true);
  const alternate=attempts.filter(asset=>asset.searchParams.has("am_retry"));
  expect(alternate).toHaveLength(alternateCount);
  const keys=alternate.map(asset=>{
    expect([...asset.searchParams.keys()]).toEqual(["am_retry"]);
    const key=asset.searchParams.get("am_retry");
    expect(key).toMatch(/^[a-f0-9]{32}$/);
    return key;
  });
  expect(new Set(keys).size).toBe(alternateCount);
}

test("页面脚本 525 后原位恢复：只点击一次、同一构建模块、没有业务重发", async({page})=>{
  let allowed=false;
  const fault=await updatesChunkFault(page,()=>allowed);
  const url="/system/updates?return=maintenance#notes";
  await page.goto(url);
  const retry=page.getByRole("button",{name:"重试加载"});
  await expect(retry).toBeVisible();
  expect(fault.updateReads()).toBe(0);
  assertSameChunk(fault.attempts,0);
  allowed=true;
  await retry.click();
  await expect(page.getByText("运行版本 v7.4.1")).toBeVisible();
  assertSameChunk(fault.attempts,1);
  await expect(page.getByRole("button",{name:"重试加载"})).toHaveCount(0);
  expect(fault.documents()).toBe(1);
  expect(new URL(page.url()).pathname+new URL(page.url()).search+new URL(page.url()).hash).toBe(url);
  expect(fault.writes).toEqual([]);
});

test("页面脚本 525 后原地址恢复，不自动刷新或重发更新操作", async ({page})=>{
  let allowed=false;
  const fault=await updatesChunkFault(page,()=>allowed);
  const url="/system/updates?return=maintenance#notes";
  await page.goto(url);
  const retry=page.getByRole("button",{name:"重试加载"});
  const reload=page.getByRole("button",{name:"刷新当前页"});
  await expect(retry).toBeVisible();
  await retry.click();
  await expect(reload).toBeVisible();
  assertSameChunk(fault.attempts,1);
  expect(fault.documents()).toBe(1);
  expect(fault.updateReads()).toBe(0);
  expect(new URL(page.url()).pathname+new URL(page.url()).search+new URL(page.url()).hash).toBe(url);
  allowed=true;
  await reload.click();
  // The original URL is still unavailable intentionally (or cached). No
  // automatic execution/reload loop: only a new explicit click can recover it.
  await expect(retry).toBeVisible();
  expect(fault.documents()).toBe(2);
  expect(fault.updateReads()).toBe(0);
  assertSameChunk(fault.attempts,1);
  await retry.click();
  await expect(page.getByText("运行版本 v7.4.1")).toBeVisible();
  assertSameChunk(fault.attempts,2);
  expect(fault.documents()).toBe(2);
  expect(new URL(page.url()).pathname+new URL(page.url()).search+new URL(page.url()).hash).toBe(url);
  expect(fault.writes).toEqual([]);
});

for(const succeeds of [true,false]){
  test(`备用脚本挂起时离开并返回，当前页面自动接收${succeeds?"成功":"失败"}且只生成一个请求`,async({page})=>{
    let release!:()=>void;
    const hold=new Promise<void>(resolve=>{release=resolve;});
    const fault=await updatesChunkFault(page,()=>succeeds,()=>hold);
    const url="/system/updates?return=maintenance#notes";
    const currentUrl=()=>new URL(page.url()).pathname+new URL(page.url()).search+new URL(page.url()).hash;
    try{
      await page.goto(url);
      await page.getByRole("button",{name:"重试加载"}).click();
      await expect.poll(()=>fault.attempts.filter(asset=>asset.searchParams.has("am_retry")).length).toBe(1);
      await expect(page.getByRole("button",{name:"正在重试…"})).toBeDisabled();
      expect(fault.updateReads()).toBe(0);
      await page.getByRole("link",{name:"媒体库",exact:true}).click();
      await expect(page.getByRole("heading",{name:"媒体库",exact:true})).toBeVisible();
      await expect(page.getByRole("button",{name:"正在重试…"})).toHaveCount(0);
      await page.goBack({waitUntil:"commit"});
      await expect(page.getByRole("button",{name:"正在重试…"})).toBeDisabled();
      await expect(page.getByRole("button",{name:"重试加载"})).toHaveCount(0);
      expect(currentUrl()).toBe(url);
      expect(fault.updateReads()).toBe(0);
      assertSameChunk(fault.attempts,1);
      release();
      if(succeeds){
        await expect(page.getByText("运行版本 v7.4.1")).toBeVisible();
        expect(fault.updateReads()).toBe(1);
      }else{
        await expect(page.getByRole("button",{name:"刷新当前页"})).toBeVisible();
        expect(fault.updateReads()).toBe(0);
      }
      await expect(page.getByRole("button",{name:"重试加载"})).toHaveCount(0);
      assertSameChunk(fault.attempts,1);
      expect(fault.documents()).toBe(1);
      expect(currentUrl()).toBe(url);
      expect(fault.writes).toEqual([]);
    }finally{release();}
  });
}

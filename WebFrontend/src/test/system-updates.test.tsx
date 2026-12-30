import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SystemUpdatesPage } from "../features/system/pages/SystemUpdatesPage";
import { fetchUpdateStatus, updateCacheKey, updateQueryKey } from "../features/system/updates/model";

const base = {
  available: true, automatic: true, suiteAutomatic: false, checkedAt: "2026-10-26T12:00:00Z", intervalHours: 24,
  components: [{ id: "pansou", name: "PanSou", currentVersion: "old", latestVersion: "new", source: "ghcr.io/fish2018/pansou-web:latest", canUpdate: true, updateAvailable: true, automatic: true }],
};
function mount(status: object = base) {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => new Response(JSON.stringify(init?.method ? { requestId: "10000000-0000-0000-0000-000000000001" } : status), { status: init?.method ? 202 : 200, headers: { "Content-Type": "application/json" } }));
  renderPage(fetchMock);
  return fetchMock;
}
function renderPage(fetchMock: typeof fetch) {
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><MemoryRouter><SystemUpdatesPage /></MemoryRouter></QueryClientProvider>);
  return client;
}
beforeEach(() => { localStorage.clear(); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); });

describe("系统更新", () => {
  it.each([
    ["v7.0.5", true], ["v7.0.6", false], ["7.0.6", false], [null, false], ["dev", false],
  ] as const)("仅在热更新后提示基础镜像差异 %s", async (nativeImageVersion, show) => {
    mount({ available: true, connected: true, updateMode: "nas", suiteVersion: "v7.0.6", nativeImageVersion });
    expect(await screen.findByText("运行版本 v7.0.6")).toBeVisible();
    expect(Boolean(screen.queryByText(/基础镜像/))).toBe(show);
  });

  it("飞牛模式仅手动查正式版，失败后不把上次结果当成最新", async () => {
    const status = { available: true, connected: true, updateMode: "nas", suiteVersion: "v7.0.4" };
    let fail = false;
    const request = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const checking = String(input).endsWith("/check");
      if (checking) expect(init?.method).toBe("POST");
      const body = !checking ? status : fail ? { detail: "无法核实正式版" } : {
        ...status, checkedAt: "2026-12-29T12:00:00Z", nasVersionState: "current", targetVersion: "v7.0.4",
      };
      return new Response(JSON.stringify(body), { status: checking && fail ? 502 : 200, headers: { "Content-Type": "application/json" } });
    });
    renderPage(request);
    expect(await screen.findByText("运行版本 v7.0.4")).toBeVisible();
    expect(screen.queryByRole("switch")).toBeNull();
    expect(screen.queryByText(/未发现更新|安装组件更新/)).toBeNull();
    expect(request).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "检查更新" }));
    expect(await screen.findByText("未发现更新")).toBeVisible();
    fail = true;
    fireEvent.click(screen.getByRole("button", { name: "检查更新" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("无法核实正式版");
    expect(screen.queryByText("未发现更新")).toBeNull();
    expect(screen.queryByText(/上次检查/)).toBeNull();
    expect(request).toHaveBeenCalledTimes(3);
  });

  it("开发版在没有版本证据时不提示已是最新", async () => {
    mount({ available: true, connected: true, updateMode: "nas", suiteVersion: "dev" });
    expect(await screen.findByText("运行版本 开发版")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "检查更新" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("未能核实");
    expect(screen.queryByText("未发现更新")).toBeNull();
  });

  it("自建套件与 PanSou 独立保存，重新打开页面仍保持原策略", async () => {
    let automatic = true;
    let suiteAutomatic = false;
    let run: { id: string; phase: string; services: string[]; startedAt: string } | null = null;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith('/policy')) {
        const payload = JSON.parse(String(init?.body));
        if (payload.target === 'suite') suiteAutomatic = payload.automatic;
        else automatic = payload.automatic;
        const id = new Headers(init?.headers).get('X-Update-Request-ID')!;
        run = { id, phase: 'succeeded', services: payload.target === 'suite' ? ['automedia', 'drivemby-size-relay', 'update-controller'] : [], startedAt: new Date().toISOString() };
        return new Response(JSON.stringify({ requestId: id }), { status: 202, headers: { 'Content-Type': 'application/json' } });
      }
      const body = String(input).endsWith('/resolve') ? { requestId: run?.id, state: 'finished', operation: 'policy', run }
        : { ...base, automatic, suiteAutomatic, run, runDetails: run ? { runId: run.id, phase: run.phase, operation: 'policy', updatedAt: run.startedAt } : null };
      return new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } });
    });
    renderPage(fetchMock);
    await screen.findByText('组件版本');
    fireEvent.click(screen.getByText('更新设置', { exact: true }));
    const suite = screen.getByRole('switch', { name: '自建套件' });
    const pansou = screen.getByRole('switch', { name: 'PanSou' });
    expect(suite).not.toBeChecked(); expect(pansou).toBeChecked();
    fireEvent.click(suite);
    await waitFor(() => expect(suite).toBeChecked());
    await waitFor(() => expect(pansou).toBeEnabled());
    fireEvent.click(pansou);
    await waitFor(() => expect(pansou).not.toBeChecked());
    expect(suite).toBeChecked();
    cleanup(); renderPage(fetchMock);
    await screen.findByText('组件版本');
    fireEvent.click(screen.getByText('更新设置', { exact: true }));
    const reopened = screen.getByRole('switch', { name: '自建套件' });
    expect(reopened).toBeChecked();
    expect(screen.getByRole('switch', { name: 'PanSou' })).not.toBeChecked();
    fireEvent.click(reopened);
    await waitFor(() => expect(reopened).not.toBeChecked());
    expect(screen.getByRole('switch', { name: 'PanSou' })).not.toBeChecked();
    const writes = fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/policy'));
    expect(writes.map(([, init]) => JSON.parse(String(init?.body))))
      .toEqual([{ target: 'suite', automatic: true }, { automatic: false }, { target: 'suite', automatic: false }]);
    expect(new Set(writes.map(([, init]) => new Headers(init?.headers).get('X-Update-Request-ID'))).size).toBe(3);
  });

  it("回执确认策略已保存后立即刷新开关，不停留在旧值或重复提交", async () => {
    let id = '';
    let receiptSeen = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const run = { id, phase: 'succeeded', services: ['automedia', 'drivemby-size-relay', 'update-controller'], startedAt: new Date().toISOString() };
      if (String(input).endsWith('/policy')) {
        id = new Headers(init?.headers).get('X-Update-Request-ID')!;
        throw new TypeError('response lost after acceptance');
      }
      if (String(input).endsWith('/resolve')) {
        receiptSeen = true;
        return new Response(JSON.stringify({ requestId: id, state: 'finished', operation: 'policy', run }), { headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ ...base, suiteAutomatic: receiptSeen, run: receiptSeen ? run : null,
        runDetails: receiptSeen ? { runId: id, operation: 'policy', phase: run.phase, updatedAt: run.startedAt } : null }), { headers: { 'Content-Type': 'application/json' } });
    });
    renderPage(fetchMock);
    await screen.findByText('组件版本');
    fireEvent.click(screen.getByText('更新设置', { exact: true }));
    const suite = screen.getByRole('switch', { name: '自建套件' });
    fireEvent.click(suite);
    await waitFor(() => expect(suite).toBeChecked());
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/policy'))).toHaveLength(1);
    expect(screen.getByRole('switch', { name: 'PanSou' })).toBeChecked();
  });

  it("旧执行器禁用自建套件开关，保留 PanSou 原策略入口", async () => {
    mount({ ...base, suiteAutomatic: undefined });
    await screen.findByText('组件版本');
    fireEvent.click(screen.getByText('更新设置', { exact: true }));
    expect(screen.getByRole('switch', { name: '自建套件' })).toBeDisabled();
    expect(screen.getByRole('switch', { name: '自建套件' })).not.toBeChecked();
    expect(screen.getByRole('switch', { name: 'PanSou' })).toBeEnabled();
  });

  it.each(["check", "run", "policy"] as const)("没有 randomUUID 时仍能提交 %s 请求", async operation => {
    const browserCrypto = globalThis.crypto;
    vi.stubGlobal("crypto", { getRandomValues: (bytes: Uint8Array) => browserCrypto.getRandomValues(bytes) });
    const fetchMock = mount();
    const check = await screen.findByRole("button", { name: "检查更新" });
    await waitFor(() => expect(check).toBeEnabled());
    if (operation === "policy") {
      fireEvent.click(screen.getByText("更新设置", { exact: true }));
      fireEvent.click(screen.getByRole("switch", { name: "PanSou" }));
    } else {
      fireEvent.click(operation === "run" ? screen.getByRole("button", { name: "安装组件更新" }) : check);
    }
    await screen.findByRole("heading", { name: "已排队" });
    const requests = fetchMock.mock.calls.filter(([url]) => String(url).endsWith(`/${operation}`));
    expect(requests).toHaveLength(1);
    expect(new Headers(requests[0][1]?.headers).get("X-Update-Request-ID"))
      .toMatch(/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
  });

  it("创建请求身份失败时不留下提交状态或待确认请求，可以直接重试", async () => {
    const browserCrypto = globalThis.crypto;
    const random = vi.fn((bytes: Uint8Array) => browserCrypto.getRandomValues(bytes))
      .mockImplementationOnce(() => { throw new Error("随机源暂不可用"); });
    vi.stubGlobal("crypto", { getRandomValues: random });
    const fetchMock = mount();
    const check = await screen.findByRole("button", { name: "检查更新" });
    await waitFor(() => expect(check).toBeEnabled());
    fireEvent.click(check);
    await screen.findByText("随机源暂不可用");
    expect(check).toBeEnabled();
    expect(check).toHaveAttribute("aria-busy", "false");
    expect(screen.queryByRole("button", { name: "重新连接" })).toBeNull();
    expect(localStorage.getItem("automedia.update-intent.v1")).toBeFalsy();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method)).toHaveLength(0);
    fireEvent.click(check);
    await screen.findByRole("heading", { name: "已排队" });
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/check"))).toHaveLength(1);
  });

  it("一次点击只更新有可用来源的组件，并显示持久化排队进度", async () => {
    const fetchMock = mount();
    const update = await screen.findByRole("button", { name: "安装组件更新" });
    await waitFor(() => expect(update).toBeEnabled());
    fireEvent.click(update);
    await screen.findByRole("heading", { name: "已排队" });
    const posts = fetchMock.mock.calls.filter(([url, init]) => init?.method === "POST" && !String(url).endsWith("/resolve"));
    expect(posts).toHaveLength(1);
    expect(posts[0][0]).toBe("/api/v1/system/updates/run");
    expect(JSON.parse(String(posts[0][1]?.body))).toEqual({ services: ["pansou"] });
    expect(update).toBeDisabled();
  });

  it("执行器离线时说明原因，不能假装更新已启用", async () => {
    const fetchMock = mount({ ...base, available: false, reason: "更新执行器已离线" });
    expect(await screen.findByText("更新执行器已离线")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "检查更新" })).toBeDisabled();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method)).toHaveLength(0);
  });

  it("重启阶段保留进度，拒绝重复发起更新", async () => {
    mount({ ...base, run: { id: "10000000-0000-0000-0000-000000000001", phase: "restarting", services: ["pansou"], startedAt: base.checkedAt, message: "服务正在重启" } });
    expect(await screen.findByRole("heading", { name: "启动服务" })).toBeInTheDocument();
    expect(screen.getByText("服务正在重启")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  });
});

it("旧执行器仍返回 Agent 时保留套件交接和分项结果，隐藏 Agent", async () => {
  mount({ ...base, targetVersion: "release-2", suiteVersion: "release-1", components: [
    ...base.components,
    ...["automedia", "drivemby-size-relay", "update-controller", "drivemby-agent"].map(id => ({ id, name: id, currentVersion: "old", latestVersion: "new", source: "private release", canUpdate: true, updateAvailable: true })),
  ], run: { id: "10000000-0000-0000-0000-000000000001", phase: "handing_over", services: ["automedia", "drivemby-size-relay", "update-controller"], startedAt: base.checkedAt, message: "等待新实例接管", steps: [{ service: "automedia", state: "succeeded" }, { service: "update-controller", state: "running" }] } });
  expect(await screen.findByRole("heading", { name: "交接控制器" })).toBeInTheDocument();
  expect(screen.getByText("update-controller").closest("li")).toHaveTextContent("执行中");
  expect(screen.getByText("AutoMedia").closest("li")).toHaveTextContent("已完成");
  expect(screen.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  expect(screen.queryByText("drivemby-agent")).toBeNull();
});

it("没有可安装版本时只提供检查，旧按钮不在 DOM", async () => {
  const fetcher = mount({ ...base, components: base.components.map(component => ({
    ...component, currentVersion: "v6.2.0", latestVersion: "v6.2.0", updateAvailable: false,
  })) });
  await screen.findByText("未发现更新");
  expect(screen.queryByRole("button", { name: "安装组件更新" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "检查更新" }));
  await waitFor(() => expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST").map(([url]) => String(url)))
    .toEqual(["/api/v1/system/updates/check"]));
});

it("已存在安装候选但不可安装时，保留禁用提示且不写入", async () => {
  const fetcher = mount({ ...base, components: [{ ...base.components[0], canUpdate:false,
    updateAvailable:true, reason:"组件当前被暂停" }] });
  expect(await screen.findByText("组件当前被暂停")).toBeVisible();
  expect(screen.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  expect(fetcher.mock.calls.some(([,init]) => init?.method === "POST")).toBe(false);
});

it("交接期组件已到目标版本仍保留进度、禁用安装而不重复提交", async () => {
  const id = "10000000-0000-0000-0000-000000000011";
  const fetcher = mount({ ...base,
    components: [{ ...base.components[0], currentVersion:"v6.2.1", latestVersion:"v6.2.1", updateAvailable:false }],
    run: { id, phase:"handing_over", services:["pansou"], startedAt:base.checkedAt },
    runDetails:{runId:id, phase:"handing_over", operation:"update"},
  });
  expect(await screen.findByRole("heading", { name: "交接控制器" })).toBeVisible();
  expect(screen.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  expect(fetcher.mock.calls.some(([,init]) => init?.method === "POST")).toBe(false);
});

it("优先显示镜像迁移阻塞和恢复动作，保留完整任务链接", async () => {
  const revision = "c".repeat(40);
  const task = "7f5d7965-675c-41bd-9222-e93d81cb13b0";
  const requests = mount({ ...base, available: false, connected: false, suiteVersion: "v4.0.51", targetVersion: "v4.0.52",
    components: [{ id: "automedia", name: "AutoMedia", currentVersion: "v4.0.51", latestVersion: "v4.0.52",
      method: "nas", canUpdate: false, updateAvailable: false }],
    nasMigration: { schemaVersion: 1, state: "blocked", stage: "idle", code: "busy", nextStep: "retry_target",
      targetVersion: "v4.0.52", targetRevision: revision, holdImage: `ghcr.io/loochenx/automedia:hold-${revision}`,
      tasks: 1, jobs: 0, blockers: { taskIds: [task], jobIds: [] }, updatedAt: base.checkedAt },
  });
  const migration = await screen.findByRole("heading", { name: "镜像迁移回执" });
  const versions = screen.getByRole("heading", { name: "组件版本" });
  expect(migration.compareDocumentPosition(versions) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(screen.getByText("1 个任务待结束")).toBeVisible();
  expect(screen.getByText("仍有在途任务或排队作业。")).toBeVisible();
  expect(screen.getByRole("link", { name: "任务 7f5d7965…13b0" })).toHaveAttribute("href", `/jobs/media:${task}`);
  expect(screen.getByText("排除阻塞后，在飞牛重试目标镜像。")).toBeVisible();
  expect(screen.queryByRole("button", { name: /安装组件更新|安装网页更新|安装并重启应用/ })).toBeNull();
  expect(requests.mock.calls.every(([_, init]) => !init?.method)).toBe(true);
});

it("展示正式版本号，不展示旧提交哈希或镜像摘要", async () => {
  const commit = "a".repeat(40);
  const digest = "sha256:" + "b".repeat(64);
  mount({ ...base, suiteVersion: "v4.0.1", targetVersion: "v4.0.2", components: [
    { ...base.components[0], id: "automedia", name: "AutoMedia", currentVersion: "v4.0.1", latestVersion: "v4.0.2", source: "ghcr.io/loochenx/automedia@" + digest },
    { ...base.components[0], id: "pansou", currentVersion: commit, latestVersion: digest },
  ] });
  expect(await screen.findAllByText("v4.0.1 → v4.0.2")).toHaveLength(1);
  expect(screen.getByText("未知版本")).toBeInTheDocument();
  expect(document.body.textContent).not.toContain(commit);
  expect(document.body.textContent).not.toContain(digest);
  expect(document.body.textContent).not.toContain("ghcr.io");
});

it("正确展示并缓存历史预览版本号，最新版显示最新而非待检查", async () => {
  const beta = "v4.0.39-beta.0123456789ab";
  mount({
    ...base,
    suiteVersion: "v4.0.38",
    targetVersion: beta,
    components: [
      { ...base.components[0], id: "automedia", name: "AutoMedia", currentVersion: "v4.0.38", latestVersion: beta, updateAvailable: true, canUpdate: true },
      { ...base.components[0], id: "drivemby-size-relay", name: "大小中继", currentVersion: beta, latestVersion: beta, updateAvailable: false, canUpdate: true },
      { ...base.components[0], id: "update-controller", name: "更新控制器", currentVersion: beta, latestVersion: beta, updateAvailable: false, canUpdate: true },
    ],
    run: { id: "10000000-0000-0000-0000-000000000011", phase: "backing_up", services: ["automedia"], startedAt: new Date().toISOString(), targetVersion: beta },
  });
  expect(await screen.findByText(`v4.0.38 → ${beta}`)).toBeInTheDocument();
  expect(screen.queryByText("未知版本")).toBeNull();
  await waitFor(() => expect(localStorage.getItem(updateCacheKey)).toContain(beta));

  cleanup();
  localStorage.clear();
  mount({
    ...base,
    suiteVersion: beta,
    targetVersion: beta,
    components: [
      { ...base.components[0], id: "automedia", name: "AutoMedia", currentVersion: beta, latestVersion: beta, updateAvailable: false, canUpdate: true },
      { ...base.components[0], id: "drivemby-size-relay", name: "大小中继", currentVersion: beta, latestVersion: beta, updateAvailable: false, canUpdate: true },
      { ...base.components[0], id: "update-controller", name: "更新控制器", currentVersion: beta, latestVersion: beta, updateAvailable: false, canUpdate: true },
    ],
  });
  expect(await screen.findByText(beta)).toBeInTheDocument();
  expect(screen.getByText("未发现更新")).toHaveClass("status-ok");
  expect(screen.queryByText("待检查")).toBeNull();
  expect(screen.queryByText("未知版本")).toBeNull();
});

it("只显示 PanSou 的官方构建信息，Agent 由自身管理", async () => {
  mount({ ...base, components: [
    { ...base.components[0], id: "drivemby-agent", name: "Drivemby Agent", currentVersion: "v0.3.5", latestVersion: "v0.3.5" },
    { ...base.components[0], id: "pansou", name: "PanSou", currentVersion: "Tag latest · 构建 2026-10-08", latestVersion: "Tag latest · 构建 2026-10-10" },
  ] });
  expect(await screen.findByText("Tag latest · 构建 2026-10-08 → Tag latest · 构建 2026-10-10")).toBeInTheDocument();
  expect(screen.queryByText("v0.3.5")).toBeNull();
  expect(screen.queryByText("Drivemby Agent")).toBeNull();
  expect(screen.queryByText(/未知版本/)).toBeNull();
});

it("未知版本或不可更新时不显示最新", async () => {
  mount({ ...base, components: [
    { ...base.components[0], currentVersion: "a".repeat(40), latestVersion: "b".repeat(40), updateAvailable: false },
    { ...base.components[0], id: "automedia", currentVersion: "v4.0.23", latestVersion: "v4.0.23", updateAvailable: false, canUpdate: false },
  ] });
  expect(await screen.findByText("待检查")).toHaveClass("status-warning");
  expect(screen.getByText("不可更新")).toHaveClass("status-warning");
  expect(screen.queryByText("未发现更新")).toBeNull();
  expect(screen.queryByRole("button", { name: "安装组件更新" })).toBeNull();
});

it("安装组件更新排除已退役的组件，默认策略修改仍作用于 PanSou", async () => {
  const fetchMock = mount({ ...base, components: [
    ...base.components,
    ...["automedia", "drivemby-size-relay", "update-controller", "drivemby-agent"].map(id => ({
      ...base.components[0], id, name: id,
    })),
  ] });
  const update = await screen.findByRole("button", { name: "安装组件更新" });
  await waitFor(() => expect(update).toBeEnabled());
  fireEvent.click(screen.getByText("更新设置", { exact: true }));
  expect(screen.getByRole("switch", { name: "PanSou" })).toBeChecked();
  expect(screen.queryByText("drivemby-agent")).toBeNull();
  fireEvent.click(update);
  await screen.findByRole("heading", { name: "已排队" });
  const body = fetchMock.mock.calls.find(([url]) => String(url).endsWith('/run'))?.[1]?.body;
  expect(JSON.parse(String(body)).services).toEqual(["pansou", "automedia"]);
});

it("只有 Agent 可更新时不开放安装组件更新", async () => {
  const fetchMock = mount({ ...base, components: [{ ...base.components[0], id: "drivemby-agent", name: "Drivemby Agent" }] });
  await screen.findByText("组件版本");
  expect(screen.queryByRole("button", { name: "安装组件更新" })).toBeNull();
  expect(screen.queryByText("Drivemby Agent")).toBeNull();
  expect(fetchMock.mock.calls.filter(([, init]) => init?.method)).toHaveLength(0);
});

it("刷新时离线仍保留批次，重连只读状态而不重复提交", async () => {
  const run = { id: "10000000-0000-0000-0000-000000000003", phase: "backing_up", services: ["automedia"], startedAt: new Date().toISOString(), message: "private-message", targetVersion: "v4.0.18" };
  mount({ ...base, run });
  await screen.findByRole("heading", { name: "准备更新" });
  await waitFor(() => expect(localStorage.getItem(updateCacheKey)).toContain(run.id));
  expect(localStorage.getItem(updateCacheKey)).not.toContain("private-message");
  expect(localStorage.getItem(updateCacheKey)).not.toContain("ghcr.io");
  cleanup();
  let online = false;
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => {
    if (!online) throw new TypeError("Failed to fetch");
    return new Response(JSON.stringify({ ...base, run: { ...run, phase: "succeeded", finishedAt: new Date().toISOString() } }), { headers: { "Content-Type": "application/json" } });
  });
  renderPage(fetchMock);
  expect(await screen.findByRole("heading", { name: "准备更新" })).toBeInTheDocument();
  expect(await screen.findByText("正在重连，已保留最后进度。")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  online = true;
  fireEvent.click(screen.getByRole("button", { name: "重新连接" }));
  expect(await screen.findByRole("heading", { name: "更新完成" })).toBeInTheDocument();
  expect(fetchMock.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
  await waitFor(() => expect(localStorage.getItem(updateCacheKey)).toBe(""));
});

it("检查与更新分开显示，检查完成不要求刷新页面", async () => {
  const id = "10000000-0000-0000-0000-000000000004";
  mount({ ...base, run: { id, phase: "succeeded", services: [], startedAt: base.checkedAt }, runDetails: { runId: id, operation: "check", phase: "succeeded", updatedAt: base.checkedAt } });
  expect((await screen.findByText("上次检查")).querySelector("time")).toHaveAttribute("dateTime", base.checkedAt);
  expect(screen.queryByRole("button", { name: "刷新页面" })).toBeNull();
});

it("验证失败保留原阶段及原因，恢复未完成时禁止再次更新", async () => {
  const id = "10000000-0000-0000-0000-000000000005";
  mount({ ...base, available: false, connected: true, reason: "恢复未完成", run: { id, phase: "failed", services: ["automedia"], startedAt: base.checkedAt },
    runDetails: { runId: id, operation: "update", phase: "failed", updatedAt: base.checkedAt, failure: { code: "verification_failed", message: "更新验证失败", phase: "backing_up", stage: "hold_probe", service: "automedia" } } });
  expect(await screen.findByText("AutoMedia：更新验证失败")).toBeInTheDocument();
  expect(screen.getByText("失败阶段：验证恢复镜像")).toBeInTheDocument();
  expect(screen.getByText("恢复未完成")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "重新检查" })).toBeDisabled();
});

it("控制器心跳离线不会被误认为网页请求成功即可更新", async () => {
  mount({ ...base, connected: false, available: false, reason: "更新执行器已离线" });
  expect(await screen.findByText("更新执行器已离线")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "重新连接" })).toBeEnabled();
});

it("存储被禁用时仍可提交一次更新", async () => {
  vi.stubGlobal("localStorage", { getItem: () => { throw new Error("blocked"); }, setItem: () => { throw new Error("blocked"); } });
  const fetchMock = mount();
  const button = await screen.findByRole("button", { name: "安装组件更新" });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  await screen.findByRole("heading", { name: "已排队" });
  expect(fetchMock.mock.calls.filter(([url, init]) => init?.method === "POST" && !String(url).endsWith("/resolve"))).toHaveLength(1);
});

it("状态请求超时会中止连接，不留下无限等待", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn((_input: RequestInfo | URL, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
    init?.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
  })));
  const promise = fetchUpdateStatus(new AbortController().signal);
  const rejected = expect(promise).rejects.toThrow("连接中断");
  await vi.advanceTimersByTimeAsync(8000);
  await rejected;
});

it("控制器状态文件暂不可用时保留已确认进度，不因空响应抹掉批次", async () => {
  const id = "10000000-0000-0000-0000-000000000006";
  let state: object = { ...base, connected: true, run: { id, phase: "backing_up", services: ["automedia"], startedAt: new Date().toISOString() } };
  const client = renderPage(vi.fn(async () => new Response(JSON.stringify(state), { headers: { "Content-Type": "application/json" } })));
  await screen.findByRole("heading", { name: "准备更新" });
  await waitFor(() => expect(localStorage.getItem(updateCacheKey)).toContain(id));
  state = { available: false, connected: false, reason: "更新状态暂不可用" };
  await act(async () => { await client.refetchQueries({ queryKey: updateQueryKey }); });
  expect(await screen.findByText("更新状态暂不可用")).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "准备更新" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "安装组件更新" })).toBeDisabled();
  expect(localStorage.getItem(updateCacheKey)).toContain(id);
});

it("提交后立即读取状态，旧响应不会解除排队或允许重复提交", async () => {
  let current: object = { ...base, run: { id: "10000000-0000-0000-0000-000000000099",
    phase: "succeeded", services: ["pansou"], startedAt: new Date(Date.now() + 3600_000).toISOString() } };
  const id = "10000000-0000-0000-0000-000000000007";
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => new Response(
    JSON.stringify(init?.method ? { requestId: id } : current),
    { status: init?.method ? 202 : 200, headers: { "Content-Type": "application/json" } },
  ));
  const client = renderPage(fetchMock);
  const button = await screen.findByRole("button", { name: "安装组件更新" });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  await screen.findByRole("heading", { name: "已排队" });
  await waitFor(() => expect(fetchMock.mock.calls.filter(([url, init]) => url === "/api/v1/system/updates" && !init?.method)).toHaveLength(2));
  expect(button).toBeDisabled();
  fireEvent.click(button);
  expect(fetchMock.mock.calls.filter(([url, init]) => init?.method === "POST" && !String(url).endsWith("/resolve"))).toHaveLength(1);
  current = { ...base, run: { id, phase: "succeeded", services: ["pansou"], startedAt: new Date().toISOString() } };
  await act(async () => { await client.refetchQueries({ queryKey: updateQueryKey }); });
  await screen.findByRole("heading", { name: "更新完成" });
});

it("提交断线后旧批次不能被当作确认，不自动重复发送请求", async () => {
  const id = "10000000-0000-0000-0000-000000000008";
  const current = { ...base, run: { id, phase: "succeeded", services: ["pansou"], startedAt: new Date().toISOString() } };
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method) throw new TypeError("Lost response");
    return new Response(JSON.stringify(current), { headers: { "Content-Type": "application/json" } });
  });
  const client = renderPage(fetchMock);
  const button = await screen.findByRole("button", { name: "安装组件更新" });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  await screen.findByText("提交结果待确认，正在重连。");
  await act(async () => { await client.refetchQueries({ queryKey: updateQueryKey }); });
  expect(button).toBeDisabled();
  expect(screen.getByRole("button", { name: "重新连接" })).toBeEnabled();
  expect(fetchMock.mock.calls.filter(([url, init]) => init?.method === "POST" && !String(url).endsWith("/resolve"))).toHaveLength(1);
});

it("服务器确认请求未送达后可重试，发送请求带唯一身份且不会自动重发", async () => {
  let identifier = "";
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith('/resolve')) return new Response(JSON.stringify({ requestId: identifier, state: 'not_received' }), { headers: { 'Content-Type': 'application/json' } });
    if (init?.method) {
      identifier = new Headers(init.headers).get('X-Update-Request-ID')!;
      throw new TypeError('request did not arrive');
    }
    return new Response(JSON.stringify(base), { headers: { 'Content-Type': 'application/json' } });
  });
  renderPage(fetchMock);
  const button = await screen.findByRole('button', { name: '安装组件更新' });
  await waitFor(() => expect(button).toBeEnabled()); fireEvent.click(button);
  await screen.findByText('请求未送达，请重试。');
  expect(identifier).toMatch(/^[a-f0-9-]{36}$/);
  expect(button).toBeEnabled();
  expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/run'))).toHaveLength(1);
});

it("未观察到原批次时通过回执恢复完成状态，不永久停在排队", async () => {
  const identifier = '10000000-0000-0000-0000-000000000009';
  const later = '10000000-0000-0000-0000-000000000010';
  let accepted = false;
  const done = { id: identifier, phase: 'succeeded', services: ['pansou'], startedAt: new Date().toISOString() };
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    let body: object;
    if (String(input).endsWith('/resolve')) body = { requestId: identifier, state: 'finished', operation: 'update', run: done };
    else if (init?.method) { accepted = true; body = { requestId: identifier }; }
    else body = accepted ? { ...base, run: { ...done, id: later, services: [] },
      runDetails: { runId: later, operation: 'check', phase: 'succeeded', updatedAt: done.startedAt } } : base;
    return new Response(JSON.stringify(body), { status: init?.method && !String(input).endsWith('/resolve') ? 202 : 200, headers: { 'Content-Type': 'application/json' } });
  });
  renderPage(fetchMock);
  const button = await screen.findByRole('button', { name: '安装组件更新' });
  await waitFor(() => expect(button).toBeEnabled()); fireEvent.click(button);
  await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/resolve'))).toBe(true));
  await waitFor(() => expect(screen.queryByRole('heading', { name: '已排队' })).toBeNull());
  expect(await screen.findByText('上次检查')).toBeInTheDocument();
  expect(screen.queryByRole('heading', { name: '更新完成' })).toBeNull();
  expect(screen.queryByRole('heading', { name: '已排队' })).toBeNull();
  expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/run'))).toHaveLength(1);
});

it("自动确认期间的重连点击不会变成检查提交", async () => {
  let identifier = '';
  let resolveReceipt!: (response: Response) => void;
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith('/resolve')) return new Promise<Response>(resolve => { resolveReceipt = resolve; });
    if (init?.method) {
      identifier = new Headers(init.headers).get('X-Update-Request-ID') || '';
      throw new TypeError('network unavailable');
    }
    return new Response(JSON.stringify(base), { headers: { 'Content-Type': 'application/json' } });
  });
  renderPage(fetchMock);
  const update = await screen.findByRole('button', { name: '安装组件更新' });
  await waitFor(() => expect(update).toBeEnabled()); fireEvent.click(update);
  const reconnect = await screen.findByRole('button', { name: '重新连接' });
  await waitFor(() => expect(resolveReceipt).toBeDefined());
  fireEvent.pointerDown(reconnect);
  await act(async () => { resolveReceipt(new Response(JSON.stringify({ requestId: identifier, state: 'not_received' }), { headers: { 'Content-Type': 'application/json' } })); });
  await screen.findByText('请求未送达，请重试。');
  fireEvent.pointerUp(reconnect); fireEvent.click(reconnect);
  expect(fetchMock.mock.calls.filter(([url, init]) => init?.method && !String(url).endsWith('/resolve'))).toHaveLength(1);
  expect(screen.getByRole('button', { name: '检查更新' })).toBeEnabled();
});

it("只在执行器仍接受取消时提交当前批次", async () => {
  const run = { id: "10000000-0000-0000-0000-000000000001", phase: "waiting_idle", services: ["automedia"], startedAt: base.checkedAt };
  const post = vi.fn();
  let cancelled = false;
  renderPage(async (input, init) => {
    if (init?.method === "POST") {
      post(String(input));
      cancelled = true;
      return Response.json({ requestId: run.id }, { status: 202 });
    }
    return Response.json({
      ...base, canCancel: !cancelled, drain: cancelled ? null : { tasks: 1, jobs: 2 },
      run: cancelled ? { ...run, phase: "failed", message: "更新已取消" } : run,
    });
  });
  expect(await screen.findByText("待结束的任务 1 项，作业 2 项")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "取消本次更新" }));
  expect(await screen.findByRole("heading", { name: "更新已取消" })).toBeInTheDocument();
  expect(post).toHaveBeenCalledExactlyOnceWith(`/api/v1/system/updates/requests/${run.id}/cancel`);
  expect(screen.queryByRole("button", { name: "取消本次更新" })).not.toBeInTheDocument();
});


it.each([
  ["web", "只更新网页，刷新后生效。后台任务继续运行。"],
  ["backend", "任务结束后重启 AutoMedia，页面会短暂断开。"],
])("提交所展示的 %s 安装预览", async (method, description) => {
  const planToken = "a".repeat(64);
  const fetchMock = mount({ ...base, planToken, components: [{ ...base.components[0], id: "automedia",
    name: "AutoMedia", method, currentVersion: "v4.0.44", latestVersion: "v4.0.45" }] });
  await screen.findByText(description);
  expect(screen.queryByRole("button", { name: "检查更新" })).not.toBeInTheDocument();
  const install = screen.getByRole("button", { name: method === "web" ? "安装网页更新" : "安装并重启应用" });
  expect(install).toHaveAccessibleDescription(description);
  fireEvent.click(install);
  await waitFor(() => expect(fetchMock.mock.calls.find(([url]) => String(url).endsWith("/run"))?.[1]?.body)
    .toBe(JSON.stringify({ services: ["automedia"], planToken })));
});

it("飞牛升级提示使用当前镜像的 Docker Hub 发布源", async () => {
  mount({ ...base, components: [{ ...base.components[0],
    id: "automedia", name: "AutoMedia", method: "nas", currentVersion: "v4.0.55", latestVersion: "v4.0.56",
    source: "docker.io/loochenx/automedia:release-latest", updateAvailable: false, canUpdate: false,
  }] });
  fireEvent.click(await screen.findByText("目标镜像"));
  expect(screen.getByText("docker.io/loochenx/automedia:v4.0.56")).toBeVisible();
});

it("等待时可以打开具体任务和作业", async () => {
  mount({ ...base, run: { id: "wait", phase: "waiting_idle", services: ["automedia"], startedAt: new Date().toISOString() },
    drain: { tasks: 7, jobs: 1 }, blockers: { taskIds: ["pipeline-1"], jobIds: ["job-1"] } });
  expect(await screen.findByRole("link", { name: "任务 pipeline-1" })).toHaveAttribute("href", "/jobs/media:pipeline-1");
  expect(screen.getByRole("link", { name: "作业 job-1" })).toHaveAttribute("href", "/jobs/job:job-1");
  expect(screen.getByText("待结束的任务 7 项，作业 1 项")).toBeVisible();
});

it("恢复结果保留版本，并支持在无剪贴板权限时手动复制", async () => {
  const message = "已恢复到 v4.0.44，已通过就绪检查。";
  mount({ ...base, run: { id: "restore", phase: "failed", services: ["automedia"], startedAt: new Date().toISOString(),
    steps: [{ service: "automedia", state: "recovered", message }] },
    runDetails: { runId: "restore", phase: "failed", operation: "update", failure: { code: "verification_failed",
      message: "更新验证失败", phase: "validating", service: "automedia" } } });
  expect(await screen.findByText(message)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "复制诊断信息" }));
  const manual = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "请手动复制诊断信息" });
  expect(manual.value).toContain(message);
});


it.each(["web", "backend", "nas"])("已最新的 %s 检查只请求发布信息，不提交安装", async method => {
  const fetchMock = mount({ ...base, planToken: null, components: [{ ...base.components[0], id: "automedia", name: "AutoMedia",
    method, currentVersion: "v6.1.4", latestVersion: "v6.1.4", canUpdate: false, updateAvailable: false }] });
  const check = await screen.findByRole("button", { name: "检查更新" });
  await waitFor(() => expect(check).toBeEnabled());
  expect(screen.queryByRole("button", { name: /安装.*(更新|应用)/ })).toBeNull();
  fireEvent.click(check);
  await waitFor(() => expect(fetchMock.mock.calls.filter(([,init]) => init?.method === "POST").map(([url]) => String(url)))
    .toEqual(["/api/v1/system/updates/check"]));
  expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/run") || String(url).endsWith("/policy"))).toBe(false);
});

it("已有安装预览时仍可只刷新版本，不同意安装也不改策略", async () => {
  const req = mount({ ...base, planToken: "c".repeat(64), components: [{ ...base.components[0], id:"automedia",
    name:"AutoMedia", method:"backend", currentVersion:"v6.1.4", latestVersion:"v6.2.0" }] });
  expect(await screen.findByRole("button",{name:"安装并重启应用"})).toBeEnabled();
  fireEvent.click(screen.getByText("更新设置",{exact:true}));
  fireEvent.click(screen.getByRole("button",{name:"重新检查版本"}));
  await waitFor(() => expect(req.mock.calls.filter(([,init]) => init?.method === "POST").map(([url])=>String(url)))
    .toEqual(["/api/v1/system/updates/check"]));
});

describe("更新检查结果以 registry 实际核对时间为准", () => {
  const id = "10000000-0000-0000-0000-000000000019";
  const native = { id: "automedia", name: "AutoMedia", method: "nas", currentVersion: "v6.3.13", latestVersion: "v6.3.13", updateAvailable: false, canUpdate: false };
  it("已有版本相同但无检查证据，不显示最新结果，也不自动提交", async () => {
    const calls = mount({ ...base, checkedAt: null, suiteVersion: native.currentVersion, components: [native],
      run: { id, services: [], startedAt: base.checkedAt, phase: "succeeded" },
      runDetails: { runId: id, phase: "succeeded", operation: "check", updatedAt: base.checkedAt } });
    expect(await screen.findByText("待检查")).toBeVisible();
    expect(screen.queryByText("未发现更新")).toBeNull();
    expect(screen.queryByText("上次检查")).toBeNull();
    expect(calls.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });
  it("排队重查时不拿旧结果当本次结论，旧的实际检查时间保留", async () => {
    mount({ ...base, suiteVersion: native.currentVersion, components: [native],
      run: { id, services: [], startedAt: base.checkedAt, phase: "queued" },
      runDetails: { runId: id, phase: "queued", operation: "check", updatedAt: base.checkedAt } });
    expect(await screen.findByText("检查中")).toBeVisible();
    expect(screen.queryByText("未发现更新")).toBeNull();
    expect(screen.getByText("上次检查").querySelector("time")).toHaveAttribute("dateTime", base.checkedAt);
  });
  it.each(["disconnected", "failed"])("%s 不把之前未发现更新显示为本次成功", async reason => {
    mount({ ...base, connected: reason !== "disconnected", available: reason !== "disconnected", suiteVersion: native.currentVersion, components: [native],
      run: reason === "failed" ? { id, services: [], startedAt: base.checkedAt, phase: "failed" } : null,
      runDetails: reason === "failed" ? { runId: id, phase: "failed", operation: "check", updatedAt: base.checkedAt } : null });
    expect(await screen.findByText("上次未发现更新")).toHaveClass("status-warning");
    expect(screen.queryByText("未发现更新")).toBeNull();
    expect(screen.getByText("上次检查").querySelector("time")).toHaveAttribute("dateTime", base.checkedAt);
  });
});

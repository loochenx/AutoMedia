import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SystemUpdatesPage } from "../pages/SystemUpdatesPage";

const base = {
  available: true, automatic: true, checkedAt: "2026-10-26T12:00:00Z", intervalHours: 24,
  components: [{ id: "pansou", name: "PanSou", currentVersion: "old", latestVersion: "new", source: "ghcr.io/fish2018/pansou-web:latest", canUpdate: true, updateAvailable: true, automatic: true }],
};
function mount(status: object = base) {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => new Response(JSON.stringify(init?.method ? { requestId: "10000000-0000-0000-0000-000000000001" } : status), { status: init?.method ? 202 : 200, headers: { "Content-Type": "application/json" } }));
  vi.stubGlobal("fetch", fetchMock);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><SystemUpdatesPage /></MemoryRouter></QueryClientProvider>);
  return fetchMock;
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("系统更新", () => {
  it("一次点击只更新有可用来源的组件，并显示持久化排队进度", async () => {
    const fetchMock = mount();
    const update = await screen.findByRole("button", { name: "一键更新" });
    await waitFor(() => expect(update).toBeEnabled());
    fireEvent.click(update);
    await screen.findByRole("heading", { name: "已排队" });
    const posts = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts).toHaveLength(1);
    expect(posts[0][0]).toBe("/api/v1/system/updates/run");
    expect(JSON.parse(String(posts[0][1]?.body))).toEqual({ services: ["pansou"] });
    expect(update).toBeDisabled();
  });

  it("执行器离线时说明原因，不能假装更新已启用", async () => {
    const fetchMock = mount({ ...base, available: false, reason: "更新执行器已离线" });
    expect(await screen.findByText("更新执行器已离线")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "一键更新" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "检查更新" })).toBeDisabled();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method)).toHaveLength(0);
  });

  it("重启阶段保留进度，拒绝重复发起更新", async () => {
    mount({ ...base, run: { id: "10000000-0000-0000-0000-000000000001", phase: "restarting", services: ["pansou"], startedAt: base.checkedAt, message: "服务正在重启" } });
    expect(await screen.findByRole("heading", { name: "启动服务" })).toBeInTheDocument();
    expect(screen.getByText("服务正在重启")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "一键更新" })).toBeDisabled();
  });
});

it("显示五组件、控制器交接和分项结果，阻止重复更新", async () => {
  mount({ ...base, targetVersion: "release-2", suiteVersion: "release-1", components: [
    ...base.components,
    ...["mediaauto", "drivemby-size-relay", "update-controller", "drivemby-agent"].map(id => ({ id, name: id, currentVersion: "old", latestVersion: "new", source: "private release", canUpdate: true, updateAvailable: true })),
  ], run: { id: "10000000-0000-0000-0000-000000000001", phase: "handing_over", services: ["mediaauto", "drivemby-size-relay", "update-controller"], startedAt: base.checkedAt, message: "等待新实例接管", steps: [{ service: "mediaauto", state: "succeeded" }, { service: "update-controller", state: "running" }] } });
  expect(await screen.findByRole("heading", { name: "交接控制器" })).toBeInTheDocument();
  expect(screen.getByText("更新控制器：执行中")).toBeInTheDocument();
  expect(screen.getByText("MediaAuto：已完成")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "一键更新" })).toBeDisabled();
});

it("没有新版本时不提交无效更新", async () => {
  mount({ ...base, components: base.components.map(component => ({ ...component, updateAvailable: false })) });
  await screen.findByText("组件版本");
  expect(screen.getByRole("button", { name: "一键更新" })).toBeDisabled();
});

it("展示正式版本号，不展示旧提交哈希或镜像摘要", async () => {
  const commit = "a".repeat(40);
  const digest = "sha256:" + "b".repeat(64);
  mount({ ...base, suiteVersion: "v4.0.1", targetVersion: "v4.0.2", components: [
    { ...base.components[0], id: "mediaauto", name: "MediaAuto", currentVersion: "v4.0.1", latestVersion: "v4.0.2", source: "ghcr.io/loochenx/mediaauto@" + digest },
    { ...base.components[0], id: "drivemby-agent", currentVersion: commit, latestVersion: digest },
  ] });
  expect(await screen.findByText("自建套件：v4.0.1 · 最新：v4.0.2")).toBeInTheDocument();
  expect(screen.getByText("v4.0.1 → v4.0.2")).toBeInTheDocument();
  expect(screen.getByText("未知版本")).toBeInTheDocument();
  expect(document.body.textContent).not.toContain(commit);
  expect(document.body.textContent).not.toContain(digest);
  expect(document.body.textContent).not.toContain("ghcr.io");
});

it("官方组件显示真实程序版本或滚动构建日期，不伪造版本号", async () => {
  mount({ ...base, components: [
    { ...base.components[0], id: "drivemby-agent", name: "Drivemby Agent", currentVersion: "v0.3.5", latestVersion: "v0.3.5" },
    { ...base.components[0], id: "pansou", name: "PanSou", currentVersion: "Tag latest · 构建 2026-10-08", latestVersion: "Tag latest · 构建 2026-10-10" },
  ] });
  expect(await screen.findByText("v0.3.5")).toBeInTheDocument();
  expect(screen.getAllByText("v0.3.5")).toHaveLength(1);
  expect(screen.getByText("Tag latest · 构建 2026-10-08 → Tag latest · 构建 2026-10-10")).toBeInTheDocument();
  expect(screen.queryByText(/未知版本/)).toBeNull();
});

it("未知版本或不可更新时不显示最新", async () => {
  mount({ ...base, components: [
    { ...base.components[0], currentVersion: "a".repeat(40), latestVersion: "b".repeat(40), updateAvailable: false },
    { ...base.components[0], id: "drivemby-agent", currentVersion: "v0.3.5", latestVersion: "v0.3.5", updateAvailable: false, canUpdate: false },
  ] });
  expect(await screen.findByText("待检查")).toHaveClass("status-warning");
  expect(screen.getByText("不可更新")).toHaveClass("status-warning");
  expect(screen.queryByText("最新")).toBeNull();
  expect(screen.getByRole("button", { name: "一键更新" })).toBeDisabled();
});

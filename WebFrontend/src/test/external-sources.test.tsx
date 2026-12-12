import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConfigurationPage } from "../pages/ConfigurationPage";
import { ResourcesPage } from "../pages/ResourcesPage";

const source = {
  id: "feed", name: "追更", kind: "rss", enabled: true, address: "https://example.org", tokenConfigured: true,
  lastCheckedAt: "2026-12-01T12:01:00Z", lastSuccessAt: null, nextRunAt: null, errorCode: "unauthorized",
  lastResultCount: 3, resourceCount: 4, unsupportedCount: 2,
};

function mount(entry = "/config?tab=sources") {
  const calls: Array<{ path: string; method: string; body: unknown }> = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init: RequestInit) => {
    const path = String(input);
    const method = init.method ?? "GET";
    calls.push({ path, method, body: init.body && JSON.parse(String(init.body)) });
    if (path === "/api/v1/settings") return Response.json({ pansouAPIAddress: "https://example.org" });
    if (path.endsWith("test/pansou")) return Response.json({ pluginCount: 1, plugins: ["插件甲"], channelCount: 1, channels: ["频道乙"] });
    if (path.endsWith("/test")) return Response.json({ message: "测试成功" });
    if (path === "/api/v1/external-sources" && method === "GET") return Response.json([source]);
    if (path.startsWith("/api/v1/resources?")) return Response.json({ items: [], total: 0 });
    return Response.json(source);
  }));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={[entry]}>{entry.startsWith("/config") ? <ConfigurationPage /> : <ResourcesPage />}</MemoryRouter>
  </QueryClientProvider>);
  return calls;
}

describe("外部来源", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("按来源展示统计，已保存的连接使用来源 ID 测试，改名不回传地址或凭据", async () => {
    const calls = mount();
    const row = within(await screen.findByRole("article", { name: "追更" }));
    expect(row.getByText("认证失败")).toBeInTheDocument();
    fireEvent.click(row.getByText(/已收录 4 条/));
    expect(row.getByText(/不支持的条目 2 条/)).toBeVisible();
    fireEvent.click(row.getByRole("button", { name: "测试" }));
    expect(await screen.findByText("追更 · 测试成功")).toBeInTheDocument();
    expect(calls.at(-1)).toEqual({ path: "/api/v1/external-sources/feed/test", method: "POST", body: undefined });
    fireEvent.click(row.getByRole("button", { name: "编辑" }));
    expect(screen.getByLabelText("Bearer Token")).toHaveValue("");
    expect(screen.getByLabelText("完整地址")).toHaveValue("");
    fireEvent.change(screen.getByLabelText("名称"), { target: { value: "改名" } });
    fireEvent.click(screen.getByRole("button", { name: "保存来源" }));
    expect(await screen.findByText("已保存来源")).toBeInTheDocument();
    expect(calls.find(call => call.method === "PATCH")?.body).toEqual({ name: "改名" });
  });

  it("改地址提醒移除旧密钥；清除已有密钥须显式选择", async () => {
    const calls = mount();
    fireEvent.click(await screen.findByRole("button", { name: "编辑" }));
    fireEvent.change(screen.getByLabelText("完整地址"), { target: { value: "https://new.example.org/rss" } });
    expect(screen.getByText(/修改地址会移除原密钥/)).toBeVisible();
    expect(screen.queryByRole("switch", { name: "清除原密钥" })).toBeNull();
    fireEvent.change(screen.getByLabelText("完整地址"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("switch", { name: "清除原密钥" }));
    fireEvent.click(screen.getByRole("button", { name: "保存来源" }));
    await waitFor(() => expect(calls.find(call => call.method === "PATCH")?.body).toEqual({ name: "追更", clearToken: true }));
  });

  it("PanSou 测试结果展示插件和频道，修改设置即隐藏上次测试", async () => {
    mount("/config?tab=pansou");
    fireEvent.click(await screen.findByRole("button", { name: "测试" }));
    fireEvent.click(await screen.findByText("插件 1 个 · 频道 1 个"));
    expect(screen.getByText(/插件甲/)).toBeVisible();
    expect(screen.getByText(/频道乙/)).toBeVisible();
    fireEvent.change(screen.getByLabelText("服务地址"), { target: { value: "https://new.example.org" } });
    expect(screen.queryByText(/插件甲/)).toBeNull();
  });

  it.each([["Torznab", "torznab"], ["RSS / Atom", "rss"]])("资源检索可按 %s 筛选", async (label, provider) => {
    const calls = mount("/resources");
    fireEvent.click(screen.getByRole("button", { name: "更多筛选" }));
    fireEvent.click(screen.getByRole("button", { name: label }));
    await waitFor(() => expect(calls.some(call => call.path.includes(`provider=${provider}`))).toBe(true));
  });
});

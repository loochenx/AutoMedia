import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConfigurationPage } from "../features/system/pages/ConfigurationPage";
import { ResourcesPage } from "../features/resources/pages/ResourcesPage";

const source = {
  id: "feed", name: "追更", kind: "rss", enabled: true, address: "https://example.org", tokenConfigured: true,
  lastCheckedAt: "2026-12-01T12:01:00Z", lastSuccessAt: null, nextRunAt: null, errorCode: "unauthorized",
  lastResultCount: 3, resourceCount: 4, unsupportedCount: 2,
};

function mount(entry = "/config?tab=sources", saved: typeof source & {enclosureEnabled?: boolean} = source) {
  const calls: Array<{ path: string; method: string; body: unknown }> = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init: RequestInit) => {
    const path = String(input);
    const method = init.method ?? "GET";
    calls.push({ path, method, body: init.body && JSON.parse(String(init.body)) });
    if (path === "/api/v1/settings") return Response.json({ pansouAPIAddress: "https://example.org" });
    if (path.endsWith("test/pansou")) return Response.json({ pluginCount: 1, plugins: ["插件甲"], channelCount: 1, channels: ["频道乙"] });
    if (path.endsWith("/test")) return Response.json({ message: "测试成功" });
    if (path === "/api/v1/external-sources" && method === "GET") return Response.json([saved]);
    if (path.startsWith("/api/v1/resources?")) return Response.json({ items: [], total: 0 });
    return Response.json(saved);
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
    fireEvent.click(row.getByRole("button", { name: "更多操作：追更" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "测试连接" }));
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

  it.each(["rss", "torznab"])("种子附件默认关闭；%s 不将测试连接当作附件授权", async kind => {
    const calls = mount();
    fireEvent.click(await screen.findByRole("button", { name: "添加来源" }));
    fireEvent.change(screen.getByLabelText("名称"), { target: { value: "来源" } });
    fireEvent.change(screen.getByLabelText("类型"), { target: { value: kind } });
    fireEvent.change(screen.getByLabelText("完整地址"), { target: { value: "https://example.org/feed" } });
    const summary = screen.getByText("种子附件（可选）");
    expect(summary.closest("details")).not.toHaveAttribute("open");
    fireEvent.click(summary);
    const toggle = screen.getByRole("switch", { name: "读取种子附件的文件清单" });
    expect(toggle).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "测试连接" }));
    expect(await screen.findByText("测试成功")).toBeVisible();
    expect(calls.find(call => call.path === "/api/v1/external-sources/test")?.body)
      .toEqual({ kind, url: "https://example.org/feed" });
    fireEvent.click(screen.getByRole("button", { name: "保存来源" }));
    await waitFor(() => expect(calls.find(call => call.path === "/api/v1/external-sources" && call.method === "POST")?.body)
      .toEqual({ kind, name: "来源", url: "https://example.org/feed", enabled: true }));
  });

  it("授权后只在保存时提交精确路径；不接受地址、参数或目录遍历", async () => {
    const calls = mount();
    fireEvent.click(await screen.findByRole("button", { name: "添加来源" }));
    fireEvent.change(screen.getByLabelText("名称"), { target: { value: "来源" } });
    fireEvent.change(screen.getByLabelText("类型"), { target: { value: "rss" } });
    fireEvent.change(screen.getByLabelText("完整地址"), { target: { value: "http://example.org/feed" } });
    fireEvent.click(screen.getByText("种子附件（可选）"));
    fireEvent.click(screen.getByRole("switch", { name: "读取种子附件的文件清单" }));
    expect(screen.getByText(/读取种子附件需要公开的 HTTPS/)).toBeVisible();
    expect(screen.getByRole("button", { name: "保存来源" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("完整地址"), { target: { value: "https://example.org:8443/feed" } });
    fireEvent.click(screen.getByRole("switch", { name: "读取种子附件的文件清单" }));
    expect(screen.getByText(/标准端口 443/)).toBeVisible();
    expect(screen.getByRole("button", { name: "保存来源" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("完整地址"), { target: { value: "https://example.org:443/feed" } });
    expect(screen.getByRole("switch", { name: "读取种子附件的文件清单" })).not.toBeChecked();
    fireEvent.click(screen.getByRole("switch", { name: "读取种子附件的文件清单" }));
    const field = screen.getByLabelText("允许的附件路径");
    for (const value of ["https://example.org/download", "/download?id=1", "//download", "/./download", "/abc/../download", "/download/"]) {
      fireEvent.change(field, { target: { value } });
      expect(screen.getByRole("button", { name: "保存来源" })).toBeDisabled();
    }
    fireEvent.change(field, { target: { value: "/api/v1/download" } });
    fireEvent.click(screen.getByRole("button", { name: "测试连接" }));
    expect(await screen.findByText("测试成功")).toBeVisible();
    expect(calls.find(call => call.path === "/api/v1/external-sources/test")?.body)
      .toEqual({ kind: "rss", url: "https://example.org:443/feed" });
    fireEvent.click(screen.getByRole("button", { name: "保存来源" }));
    await waitFor(() => expect(calls.find(call => call.path === "/api/v1/external-sources" && call.method === "POST")?.body)
      .toEqual({ kind: "rss", name: "来源", url: "https://example.org:443/feed", enabled: true, enclosurePath: "/api/v1/download" }));
  });

  it("已授权的路径不回填；留空保留，显式关闭传 null", async () => {
    const calls = mount("/config?tab=sources", {...source, enclosureEnabled: true});
    fireEvent.click(await screen.findByRole("button", { name: "编辑" }));
    fireEvent.click(screen.getByText("种子附件 · 已启用"));
    expect(screen.getByRole("switch", { name: "读取种子附件的文件清单" })).toBeChecked();
    expect(screen.getByLabelText("允许的附件路径")).toHaveValue("");
    fireEvent.change(screen.getByLabelText("名称"), { target: { value: "改名" } });
    fireEvent.click(screen.getByRole("button", { name: "保存来源" }));
    expect(await screen.findByText("已保存来源")).toBeVisible();
    expect(calls.filter(call => call.method === "PATCH").at(-1)?.body).toEqual({ name: "改名" });

    fireEvent.click(await screen.findByRole("button", { name: "编辑" }));
    fireEvent.click(screen.getByText("种子附件 · 已启用"));
    fireEvent.click(screen.getByRole("switch", { name: "读取种子附件的文件清单" }));
    expect(screen.queryByLabelText("允许的附件路径")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "保存来源" }));
    await waitFor(() => expect(calls.filter(call => call.method === "PATCH").at(-1)?.body)
      .toEqual({ name: "追更", enclosurePath: null }));
  });

  it("地址替换时清空前一地址的附件授权草稿", async () => {
    const calls = mount("/config?tab=sources", {...source, enclosureEnabled: true});
    fireEvent.click(await screen.findByRole("button", { name: "编辑" }));
    fireEvent.click(screen.getByText("种子附件 · 已启用"));
    fireEvent.change(screen.getByLabelText("允许的附件路径"), { target: { value: "/old/download" } });
    fireEvent.change(screen.getByLabelText("完整地址"), { target: { value: "https://new.example.org/feed" } });
    expect(screen.getByText("替换地址后不会沿用原种子附件授权。")).toBeVisible();
    expect(screen.getByRole("switch", { name: "读取种子附件的文件清单" })).not.toBeChecked();
    expect(screen.queryByLabelText("允许的附件路径")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "保存来源" }));
    await waitFor(() => expect(calls.find(call => call.method === "PATCH")?.body)
      .toEqual({ name: "追更", url: "https://new.example.org/feed" }));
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

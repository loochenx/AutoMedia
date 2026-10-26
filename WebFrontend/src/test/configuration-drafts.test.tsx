import { useRef } from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NavigationProvider } from "../contexts/NavigationContext";
import { ConfigurationPage } from "../pages/ConfigurationPage";
import { useFormDrafts } from "../components/useFormDrafts";

const initialSettings = {
  tempDir: "/old-temp", targetDir: "/old-library", localMediaRoot: "/old-local",
  redirectBaseURL: "http://nas:11580", httpProxy: "",
  tmdbAPIBaseURL: "https://api.tmdb.org/3", tmdbUseProxy: false,
  resourcePrewarmScope: "subscriptions", organizeDedupeRule: "quality",
  jobRetentionDays: 30, taskEventRetentionDays: 0, logBufferSize: 2000,
};
function Layout() {
  const ref = useRef<HTMLDivElement>(null);
  useFormDrafts(ref);
  return <div ref={ref}><ConfigurationPage /></div>;
}
function mount() {
  let settings = { ...initialSettings };
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    let payload: unknown = settings;
    if (String(input).startsWith("/api/v1/drives")) {
      payload = [{ id: "d", kind: "pan115", isDefault: true, cookieConfigured: true }];
    } else if (init?.method === "PATCH") {
      settings = { ...settings, ...JSON.parse(String(init.body)) };
      payload = { status: "ok" };
    }
    return new Response(JSON.stringify(payload), { status: 200, headers: { "Content-Type": "application/json" } });
  });
  vi.stubGlobal("fetch", fetchMock);
  const router = createMemoryRouter([{
    path: "/config", element: <NavigationProvider><Layout /></NavigationProvider>,
  }], { initialEntries: ["/config?tab=paths"] });
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><RouterProvider router={router} /></QueryClientProvider>);
  return { router, fetchMock };
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("配置页草稿的真实导航", () => {
  it("继续编辑保留路径，放弃后返回读取已保存路径", async () => {
    mount();
    const input = await screen.findByLabelText("NAS 本地根目录");
    fireEvent.focusIn(input);
    fireEvent.change(input, { target: { value: "/abandoned-new-root" } });
    fireEvent.click(screen.getByRole("link", { name: "网络与代理" }));
    fireEvent.click(await screen.findByRole("button", { name: "继续编辑" }));
    expect(screen.getByLabelText("NAS 本地根目录")).toHaveValue("/abandoned-new-root");
    fireEvent.click(screen.getByRole("link", { name: "网络与代理" }));
    fireEvent.click(await screen.findByRole("button", { name: "放弃修改并离开" }));
    await screen.findByLabelText("HTTP 代理");
    fireEvent.click(screen.getByRole("link", { name: "基础路径" }));
    expect(await screen.findByLabelText("NAS 本地根目录")).toHaveValue("/old-local");
    expect(screen.getByRole("button", { name: /保存设置/ })).toBeDisabled();
  });

  it("清除云盘目录会拦截离开，放弃后恢复原目录", async () => {
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "清除115 临时目录" }));
    expect(screen.getByRole("button", { name: /保存设置/ })).toBeEnabled();
    fireEvent.click(screen.getByRole("link", { name: "网络与代理" }));
    fireEvent.click(await screen.findByRole("button", { name: "放弃修改并离开" }));
    await screen.findByLabelText("HTTP 代理");
    fireEvent.click(screen.getByRole("link", { name: "基础路径" }));
    expect(await screen.findByText("/old-temp")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /保存设置/ })).toBeDisabled();
  });

  it("保存云盘目录后可以离开，返回仍显示已保存结果", async () => {
    const { fetchMock, router } = mount();
    fireEvent.click(await screen.findByRole("button", { name: "清除115 临时目录" }));
    const button = screen.getByRole("button", { name: /保存设置/ });
    button.focus(); fireEvent.click(button);
    await waitFor(() => expect(button).toBeDisabled());
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "PATCH" && JSON.parse(String(init.body)).tempDir === "")).toBe(true);
    fireEvent.click(screen.getByRole("link", { name: "网络与代理" }));
    await screen.findByLabelText("HTTP 代理");
    expect(router.state.location.search).toBe("?tab=network");
    expect(screen.queryByRole("dialog", { name: "有尚未保存的修改" })).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "基础路径" }));
    expect(await screen.findByText("未选择")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /保存设置/ })).toBeDisabled();
  });

  it("保存失败继续保护云盘目录草稿", async () => {
    const { fetchMock } = mount();
    fireEvent.click(await screen.findByRole("button", { name: "清除115 临时目录" }));
    fetchMock.mockRejectedValueOnce(new Error("network unavailable"));
    const button = screen.getByRole("button", { name: /保存设置/ });
    button.focus(); fireEvent.click(button);
    await waitFor(() => expect(screen.getByText("network unavailable")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("link", { name: "网络与代理" }));
    expect(await screen.findByRole("dialog", { name: "有尚未保存的修改" })).toBeInTheDocument();
  });
});

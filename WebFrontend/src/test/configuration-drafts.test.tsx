import { useRef } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NavigationProvider } from "../app/navigation/NavigationContext";
import { ConfigurationPage } from "../features/system/pages/ConfigurationPage";
import { useFormDrafts } from "../app/navigation/useFormDrafts";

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
  const router = createMemoryRouter([
    { path: "/system/config/:tab?", element: <NavigationProvider><Layout /></NavigationProvider> },
    { path: "/config", element: <NavigationProvider><Layout /></NavigationProvider> },
  ], { initialEntries: ["/system/config/paths"] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);
  return { router, fetchMock, client };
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
    await screen.findByText("设置已生效");
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "PATCH" && JSON.parse(String(init.body)).tempDir === "")).toBe(true);
    fireEvent.click(screen.getByRole("link", { name: "网络与代理" }));
    await screen.findByLabelText("HTTP 代理");
    expect(router.state.location.pathname).toBe("/system/config/network");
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


it("后台配置变更不会覆盖正在编辑的字段，保存只提交当前草稿", async () => {
  const { client, fetchMock } = mount();
  const input = await screen.findByLabelText("NAS 本地根目录");
  input.focus();
  fireEvent.change(input, { target: { value: "/my-draft" } });
  await act(async () => { client.setQueryData(["settings"], { ...initialSettings, logBufferSize: 3000, targetDir: "/remote-target" }); });
  await screen.findByText("/remote-target");
  expect(input).toHaveFocus();
  expect(await screen.findByLabelText("NAS 本地根目录")).toHaveValue("/my-draft");
  expect(screen.getByRole("button", { name: /保存设置/ })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: /保存设置/ }));
  await screen.findByText("设置已生效");
  const body = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH")?.[1]?.body;
  expect(JSON.parse(String(body))).toEqual({ localMediaRoot: "/my-draft" });
});

it("保存请求期间新输入的修改仍需保存并继续拦截离开", async () => {
  const { fetchMock } = mount();
  const input = await screen.findByLabelText("NAS 本地根目录");
  const original = fetchMock.getMockImplementation()!;
  let finish!: () => void;
  fetchMock.mockImplementation((url, init) => init?.method === "PATCH"
    ? new Promise(resolve => { finish = () => { void original(url, init).then(resolve); }; }) : original(url, init));
  fireEvent.change(input, { target: { value: "/first-draft" } });
  fireEvent.click(screen.getByRole("button", { name: /保存设置/ }));
  fireEvent.change(input, { target: { value: "/later-draft" } });
  await act(async () => { finish(); });
  await screen.findByText("设置已生效");
  expect(await screen.findByLabelText("NAS 本地根目录")).toHaveValue("/later-draft");
  expect(screen.getByRole("button", { name: /保存设置/ })).toBeEnabled();
  fireEvent.click(screen.getByRole("link", { name: "网络与代理" }));
  expect(await screen.findByRole("dialog", { name: "有尚未保存的修改" })).toBeInTheDocument();
});

it("保存后的读取失败不会用旧缓存覆盖后续编辑", async () => {
  const { client, fetchMock } = mount();
  const input = await screen.findByLabelText("NAS 本地根目录");
  const original = fetchMock.getMockImplementation()!;
  let failRead = false;
  let finish!: () => void;
  fetchMock.mockImplementation((url, init) => {
    if (init?.method === "PATCH") return new Promise(resolve => {
      finish = () => { failRead = true; void original(url, init).then(resolve); };
    });
    if (String(url) === "/api/v1/settings" && failRead) {
      failRead = false;
      return Promise.reject(new Error("读取失败"));
    }
    return original(url, init);
  });
  fireEvent.change(input, { target: { value: "/submitted" } });
  fireEvent.click(screen.getByRole("button", { name: /保存设置/ }));
  fireEvent.change(input, { target: { value: "/later-draft" } });
  await act(async () => { finish(); });
  await screen.findByText("读取失败");
  await act(async () => { await client.refetchQueries({ queryKey: ["settings"] }); });
  expect(await screen.findByLabelText("NAS 本地根目录")).toHaveValue("/later-draft");
  expect(screen.getByRole("button", { name: /保存设置/ })).toBeEnabled();
});

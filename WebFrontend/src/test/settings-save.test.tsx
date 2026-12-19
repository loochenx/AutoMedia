import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { RuntimeSettings, RuntimeTab } from "../features/system/config/RuntimePanels";

const baseSettings = {
  tempDir: "/temp",
  targetDir: "/media",
  localMediaRoot: "/media",
  redirectBaseURL: "http://192.168.0.4:11580",
  httpProxy: "",
  tmdbAPIBaseURL: "https://api.tmdb.org/3",
  tmdbUseProxy: false,
  tmdbAPIKeyConfigured: false,
  resourcePrewarmScope: "subscriptions",
  organizeDedupeRule: "quality",
  jobRetentionDays: 30,
  taskEventRetentionDays: 0,
  logBufferSize: 2000,
};

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function Tree({ tab }: { tab: RuntimeTab }) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/config?tab=${tab}`]}>
        <RuntimeSettings tab={tab} />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

let client = new QueryClient();

function renderConfig(tab: RuntimeTab, settings: Record<string, unknown> = baseSettings) {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const path = String(input).split("?")[0];
    if (path === "/api/v1/settings") return response(settings);
    if (path === "/api/v1/drives") return response([]);
    return response({ status: "ok" });
  });
  vi.stubGlobal("fetch", fetchMock);
  const view = render(<Tree tab={tab} />);
  // 切页签不是重新挂载。ConfigurationPage 把四个运行参数页签渲染在同一个
  // 位置、同一个组件类型、没有 key，React 只换 props——rerender 复现的正是
  // 这件事，所以这里能测到跨页签残留的表单状态。
  return { fetchMock, switchTo: (next: RuntimeTab) => view.rerender(<Tree tab={next} />) };
}

const savedBody = (fetchMock: ReturnType<typeof vi.fn>) => {
  const call = fetchMock.mock.calls.find(([, init]) => (init as RequestInit)?.method === "PATCH");
  expect(call).toBeTruthy();
  return JSON.parse(String((call![1] as RequestInit).body));
};

// 出事的方式是：在「基础路径」改了重定向地址没保存，走到「数据保留」
// 存别的东西，重定向地址被一起写进去——而那一改会让磁盘上每个 .strm 都得
// 重建才能播。屏幕上一个字段都看不见，按钮却是亮的。
describe("保存设置的范围", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("别的页签的未保存改动，不会点亮这一页的保存按钮", async () => {
    const { switchTo } = renderConfig("paths");
    fireEvent.change(await screen.findByLabelText("重定向地址"), {
      target: { value: "http://example.test:11580" },
    });
    expect(screen.getByRole("button", { name: /保存设置/ })).toBeEnabled();

    switchTo("retention");
    await screen.findByLabelText("作业记录保留期");
    expect(screen.getByRole("button", { name: /保存设置/ })).toBeDisabled();
  });

  it("保存只提交当前页签上看得见的字段", async () => {
    const { fetchMock, switchTo } = renderConfig("paths");
    fireEvent.change(await screen.findByLabelText("重定向地址"), {
      target: { value: "http://example.test:11580" },
    });

    switchTo("retention");
    fireEvent.click(within(await screen.findByLabelText("作业记录保留期")).getByRole("button", { name: "90 天" }));
    fireEvent.click(screen.getByRole("button", { name: /保存设置/ }));

    await waitFor(() => expect(savedBody(fetchMock)).toEqual({ jobRetentionDays: 90 }));
  });

  it("重建 STRM 的提示条留在改地址的那一页", async () => {
    const { switchTo } = renderConfig("paths");
    fireEvent.change(await screen.findByLabelText("重定向地址"), {
      target: { value: "http://example.test:11580" },
    });
    fireEvent.click(screen.getByRole("button", { name: /保存设置/ }));
    await screen.findByText(/现有 STRM 仍指向旧地址/);

    switchTo("network");
    await screen.findByLabelText("HTTP 代理");
    expect(screen.queryByText(/现有 STRM 仍指向旧地址/)).toBeNull();
  });
});

// 这一项后端一直收，界面上却只有一行「未配置」的红字，没有任何地方能填。
describe("TMDB API Key", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("填得进去，而且跟着这一页一起保存", async () => {
    const { fetchMock } = renderConfig("network");
    fireEvent.change(await screen.findByLabelText("TMDB API Key"), { target: { value: "  abc123  " } });
    fireEvent.click(screen.getByRole("button", { name: /保存设置/ }));

    await waitFor(() => expect(savedBody(fetchMock)).toEqual({ tmdbAPIKey: "abc123" }));
  });

  it("已配置时不回显密钥，只说状态并给一条清除的路", async () => {
    renderConfig("network", { ...baseSettings, tmdbAPIKeyConfigured: true });
    const input = await screen.findByLabelText("TMDB API Key");

    expect(input).toHaveValue("");
    expect(input).toHaveAttribute("type", "password");
    expect(input).toHaveAttribute("placeholder","留空保留现有 Key");
    expect(screen.queryByText(/已配置，不回显/)).toBeNull();
    expect(screen.getByRole("button", { name: "清除 Key" })).toBeTruthy();
  });
});


it("保存密钥期间新输入的密钥不会被成功回调清空", async () => {
  const { fetchMock } = renderConfig("network");
  const input = await screen.findByLabelText("TMDB API Key");
  const original = fetchMock.getMockImplementation()!;
  let finish!: () => void;
  fetchMock.mockImplementation((url, init) => init?.method === 'PATCH'
    ? new Promise(resolve => { finish = () => { void original(url, init).then(resolve); }; }) : original(url, init));
  fireEvent.change(input, { target: { value: 'submitted-key' } });
  fireEvent.click(screen.getByRole('button', { name: /保存设置/ }));
  fireEvent.change(input, { target: { value: 'later-key' } });
  await act(async () => { finish(); });
  await screen.findByText('设置已生效');
  expect(await screen.findByLabelText('TMDB API Key')).toHaveValue('later-key');
  expect(screen.getByRole('button', { name: /保存设置/ })).toBeEnabled();
});

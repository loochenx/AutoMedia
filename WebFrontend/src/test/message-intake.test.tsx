import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ResourcesPage } from "../pages/ResourcesPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const subscriptions = [
  { id: "sub-tv", title: "凡人修仙传", kind: "tv", season: 1, missingCount: 3 },
  { id: "sub-movie", title: "流浪地球2", kind: "movie", season: null, missingCount: 1 },
  { id: "sub-done", title: "斗破苍穹", kind: "tv", season: 1, missingCount: 0 },
];

const previewBody = {
  linkCount: 2,
  subscriptionCount: 1,
  rows: [
    {
      url: "https://115.com/s/swzpack",
      transferType: "share",
      transferLabel: "转存",
      hasAccessCode: true,
      structuredTitle: "凡人修仙传 第一季",
      season: 1,
      titleAgrees: true,
      state: "matched",
      matches: [{
        subscriptionId: "sub-tv",
        title: "凡人修仙传",
        kind: "tv",
        season: 1,
        titleAgrees: true,
        fills: [
          { taskId: "task-12", season: 1, episode: 12, title: null },
          { taskId: "task-14", season: 1, episode: 14, title: null },
          { taskId: "task-15", season: 1, episode: 15, title: null },
        ],
      }],
    },
    {
      url: "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
      transferType: "magnet",
      transferLabel: "115 离线下载",
      hasAccessCode: false,
      structuredTitle: "别的作品",
      season: 1,
      titleAgrees: false,
      state: "matched",
      matches: [{
        subscriptionId: "sub-tv",
        title: "凡人修仙传",
        kind: "tv",
        season: 1,
        titleAgrees: false,
        fills: [{ taskId: "task-15", season: 1, episode: 15, title: null }],
      }],
    },
  ],
};

function Address() {
  const location = useLocation();
  return <span data-testid="address">{location.pathname}{location.search}</span>;
}

function renderPage(entry = "/resources") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/resources" element={<><ResourcesPage /><Address /></>} />
          <Route path="/subscriptions/:subscriptionId" element={<Address />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function stubFetch(handlers: Record<string, unknown> = {}, calls: any[] = []) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, body: init?.body ? JSON.parse(String(init.body)) : null });
    if (url.includes("/message/preview")) {
      return response(handlers.preview ?? previewBody);
    }
    if (url.includes("/message/commit")) {
      return response(handlers.commit ?? { scanJobs: [], attachedTaskCount: 1 });
    }
    if (url.includes("/api/v1/subscriptions")) return response(subscriptions);
    if (url.includes("/resources/stats")) return response({ resourceCount: 0 });
    if (url.includes("/telegram/stats")) return response({ channelCount: 0 });
    return response({ items: [], total: 0, nextCursor: null });
  }));
  return calls;
}

async function openCompose() {
  fireEvent.click(await screen.findByRole("button", { name: "从消息补集" }));
  return screen.findByLabelText("消息原文");
}

describe("从消息补集", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("没选订阅就不能往下走", async () => {
    stubFetch();
    renderPage();
    const textarea = await openCompose();
    fireEvent.change(textarea, { target: { value: "凡人修仙传 https://115.com/s/x" } });

    const next = screen.getByRole("button", { name: "看看能补什么" });
    expect(next).toBeDisabled();
    fireEvent.click(await screen.findByLabelText("比对 凡人修仙传 第 1 季"));
    expect(next).toBeEnabled();
  });

  it("默认只列有缺口的订阅，搜索能够到其余的", async () => {
    stubFetch();
    renderPage();
    await openCompose();

    expect(await screen.findByLabelText("比对 凡人修仙传 第 1 季")).toBeInTheDocument();
    // 不缺集的那部不在默认这份名单上——贴消息是为了补东西。
    expect(screen.queryByLabelText("比对 斗破苍穹 第 1 季")).toBeNull();
    fireEvent.change(screen.getByLabelText("比对哪几部"), { target: { value: "斗破" } });
    expect(await screen.findByLabelText("比对 斗破苍穹 第 1 季")).toBeInTheDocument();
  });

  it("预览把两条链接和它们能补的地方摆出来", async () => {
    const calls = stubFetch();
    renderPage();
    const textarea = await openCompose();
    fireEvent.change(textarea, { target: { value: "一段消息" } });
    fireEvent.click(await screen.findByLabelText("比对 凡人修仙传 第 1 季"));
    fireEvent.click(screen.getByRole("button", { name: "看看能补什么" }));

    expect(await screen.findByText("115 分享")).toBeInTheDocument();
    expect(screen.getByText("磁力")).toBeInTheDocument();
    // 分享读目录之前说不清哪个文件是哪一集，所以这里不点集。
    expect(screen.getByText("凡人修仙传 · 扫描后逐集挑，这部还缺 3 集")).toBeInTheDocument();
    // 离线链接自己的文件名写着是第几集，直接点名。
    expect(screen.getByText("凡人修仙传 · S01E15")).toBeInTheDocument();
    expect(screen.getByText("带访问码")).toBeInTheDocument();

    const preview = calls.find((call) => call.url.includes("/message/preview"));
    expect(preview.body).toEqual({ text: "一段消息", subscriptionIds: ["sub-tv"] });
  });

  it("标题对不上只提示，仍然可以勾", async () => {
    stubFetch();
    renderPage();
    fireEvent.change(await openCompose(), { target: { value: "一段消息" } });
    fireEvent.click(await screen.findByLabelText("比对 凡人修仙传 第 1 季"));
    fireEvent.click(screen.getByRole("button", { name: "看看能补什么" }));

    expect(await screen.findByText("标题对不上，确认一下别贴错了")).toBeInTheDocument();
    // 提示归提示，它默认就是勾上的：作用域是你指定的，字符串比不过你。
    const checkboxes = screen.getAllByLabelText(/^用 (115 分享|磁力) .+ 补 凡人修仙传$/);
    expect(checkboxes).toHaveLength(2);
    checkboxes.forEach((box) => expect(box).toBeChecked());
  });

  it("对不上缺口的链接列出来，但没有可勾的东西", async () => {
    stubFetch({
      preview: {
        linkCount: 1,
        subscriptionCount: 1,
        rows: [{
          url: "https://115.com/s/other",
          transferType: "share",
          transferLabel: "转存",
          hasAccessCode: false,
          structuredTitle: "别的作品",
          season: null,
          titleAgrees: false,
          state: "unmatched",
          matches: [],
        }],
      },
    });
    renderPage();
    fireEvent.change(await openCompose(), { target: { value: "一段消息" } });
    fireEvent.click(await screen.findByLabelText("比对 凡人修仙传 第 1 季"));
    fireEvent.click(screen.getByRole("button", { name: "看看能补什么" }));

    expect(await screen.findByText("对不上你选的任何一部的缺口，这一条不会动。")).toBeInTheDocument();
    expect(screen.queryByLabelText(/^用 /)).toBeNull();
    expect(screen.getByLabelText("115 分享 other 没有可补的地方")).toBeDisabled();
    expect(screen.getByRole("button", { name: /确认这 0 条/ })).toBeDisabled();
  });

  it("确认时把原文一起送回去，分享不带任务号，离线链接带", async () => {
    const calls = stubFetch();
    renderPage();
    fireEvent.change(await openCompose(), { target: { value: "一段消息" } });
    fireEvent.click(await screen.findByLabelText("比对 凡人修仙传 第 1 季"));
    fireEvent.click(screen.getByRole("button", { name: "看看能补什么" }));
    fireEvent.click(await screen.findByRole("button", { name: "确认这 2 条" }));

    await waitFor(() => {
      expect(calls.some((call) => call.url.includes("/message/commit"))).toBe(true);
    });
    const commit = calls.find((call) => call.url.includes("/message/commit"));
    // 访问码写在正文里，服务端重读原文才补得回链接上——所以原文要跟着回去。
    expect(commit.body.text).toBe("一段消息");
    expect(commit.body.selections).toEqual([
      { url: "https://115.com/s/swzpack", subscriptionId: "sub-tv", taskIds: [] },
      {
        url: "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
        subscriptionId: "sub-tv",
        taskIds: ["task-15"],
      },
    ]);
  });

  it("分享扫起来之后给一个去挑集的出口", async () => {
    stubFetch({
      commit: {
        scanJobs: [{ subscriptionId: "sub-tv", title: "凡人修仙传", jobId: "job-1" }],
        attachedTaskCount: 0,
      },
    });
    renderPage();
    fireEvent.change(await openCompose(), { target: { value: "一段消息" } });
    fireEvent.click(await screen.findByLabelText("比对 凡人修仙传 第 1 季"));
    fireEvent.click(screen.getByRole("button", { name: "看看能补什么" }));
    fireEvent.click(await screen.findByRole("button", { name: "确认这 2 条" }));

    fireEvent.click(await screen.findByRole("button", { name: "去挑集" }));
    await waitFor(() => {
      expect(screen.getByTestId("address")).toHaveTextContent(
        "/subscriptions/sub-tv?action=pack&scan=job-1",
      );
    });
  });
});

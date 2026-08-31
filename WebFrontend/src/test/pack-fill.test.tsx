import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SubscriptionDetailPage } from "../pages/SubscriptionDetailPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const waitingDetail = {
  id: "sub-1",
  title: "吞噬星空",
  enabled: true,
  episodes: [
    { season: 1, episode: 84, status: "completed", taskId: "task-84" },
    { season: 1, episode: 85, status: "waiting_resource", taskId: "task-85", canResearch: true },
    { season: 1, episode: 86, status: "waiting_resource", taskId: "task-86", canResearch: true },
  ],
};

const preview = {
  url: "https://115.com/s/pack",
  subscriptionId: "sub-1",
  wantedCount: 2,
  matchedCount: 1,
  seasonUnknownCount: 1,
  fileCount: 12,
  directoriesVisited: 4,
  truncated: null,
  truncatedNote: null,
  rows: [
    {
      taskId: "task-85",
      season: 1,
      episode: 85,
      title: "试炼开启",
      status: "matched",
      fileId: "fid-85",
      fileName: "吞噬星空 S01E85 4K.mp4",
      path: "吞噬星空/S01E85 4K.mp4",
      size: 3221225472,
      note: null,
      selected: true,
      options: [
        { fileId: "fid-85", name: "吞噬星空 S01E85 4K.mp4", size: 3221225472, path: "吞噬星空/S01E85 4K.mp4" },
      ],
    },
    {
      taskId: "task-86",
      season: 1,
      episode: 86,
      title: null,
      status: "season_unknown",
      fileId: "fid-86",
      fileName: "第86集.mp4",
      path: "吞噬星空/第86集.mp4",
      size: 2147483648,
      note: "文件名没写季号，请确认是否属于这一季",
      selected: false,
      options: [
        { fileId: "fid-86", name: "第86集.mp4", size: 2147483648, path: "吞噬星空/第86集.mp4" },
      ],
    },
  ],
};

function renderPage(entry: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/subscriptions/:subscriptionId" element={<SubscriptionDetailPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("手动补集", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("没有等待资源的集时不提供补集入口", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response({
      ...waitingDetail,
      episodes: [{ season: 1, episode: 84, status: "completed", taskId: "task-84" }],
    })));

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S01E84")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "更多" }));
    expect(screen.queryByRole("menuitem", { name: "手动补集" })).not.toBeInTheDocument();
  });

  it("贴链接扫描后按预览表提交，季号不明的一集默认不收", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/pack/scan/")) {
        return response({
          state: "succeeded",
          progress: { type: "count", current: 4, total: 4 },
          detail: "读完 4 个目录",
          error: null,
          preview,
        });
      }
      if (url.includes("/pack/scan")) return response({ jobId: "job:scan-1" }, 202);
      if (url.includes("/pack/commit")) {
        return response({ transferId: "tr-1", targetDir: "/incoming/吞噬星空", episodeCount: 1, fileCount: 1 });
      }
      return response(waitingDetail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    // 补集收进了页头的「更多」——它只在还缺集的时候出现，不该常年占着页头。
    fireEvent.click(await screen.findByRole("button", { name: "更多" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "手动补集" }));
    const dialog = await screen.findByRole("dialog", { name: "手动补集 · 还缺 2 集" });
    expect(dialog).toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText("https://115.com/s/..."), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));

    // 季号不明的那一集默认不勾，所以按钮上的数字是 1 而不是 2。
    const commit = await screen.findByRole("button", { name: "转存选中的 1 集" });
    expect(screen.getByLabelText("选中 S01E85")).toBeChecked();
    expect(screen.getByLabelText("选中 S01E86")).not.toBeChecked();
    expect(screen.getByText("文件名没写季号，请确认是否属于这一季")).toBeInTheDocument();

    fireEvent.click(commit);

    await screen.findByText("已排入转存，进度在任务中心");
    const request = fetchMock.mock.calls.find(([input]) => String(input).includes("/pack/commit"));
    expect(request?.[0]).toContain("/api/v1/subscriptions/sub-1/pack/commit");
    expect(JSON.parse(String((request?.[1] as RequestInit).body))).toEqual({
      url: "https://115.com/s/pack",
      selections: [{ taskId: "task-85", fileId: "fid-85", fileName: "吞噬星空 S01E85 4K.mp4" }],
    });
  });

  it("勾上季号不明的一集后它才会被提交", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/pack/scan/")) {
        return response({ state: "succeeded", progress: {}, detail: "", error: null, preview });
      }
      if (url.includes("/pack/scan")) return response({ jobId: "job:scan-1" }, 202);
      if (url.includes("/pack/commit")) return response({ episodeCount: 2, fileCount: 2 });
      return response(waitingDetail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1?action=pack");

    fireEvent.change(await screen.findByPlaceholderText("https://115.com/s/..."), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));

    fireEvent.click(await screen.findByLabelText("选中 S01E86"));
    fireEvent.click(screen.getByRole("button", { name: "转存选中的 2 集" }));

    await screen.findByText("已排入转存，进度在任务中心");
    const request = fetchMock.mock.calls.find(([input]) => String(input).includes("/pack/commit"));
    const body = JSON.parse(String((request?.[1] as RequestInit).body));
    expect(body.selections.map((item: any) => item.taskId)).toEqual(["task-85", "task-86"]);
  });

  it("扫描失败时说明原因并允许换个链接", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/pack/scan/")) {
        return response({
          state: "failed",
          progress: {},
          detail: null,
          error: { code: "access_code_invalid", message: "分享需要访问码" },
          preview: null,
        });
      }
      if (url.includes("/pack/scan")) return response({ jobId: "job:scan-1" }, 202);
      return response(waitingDetail);
    }));

    renderPage("/subscriptions/sub-1?action=pack");

    fireEvent.change(await screen.findByPlaceholderText("https://115.com/s/..."), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));

    expect(await screen.findByText("分享需要访问码")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "换个链接" }));
    expect(screen.getByPlaceholderText("https://115.com/s/...")).toBeInTheDocument();
  });
});

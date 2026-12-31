import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SubscriptionDetailPage } from "../features/subscriptions/pages/SubscriptionDetailPage";
import { optionLabels } from "../features/subscriptions/components/packParts";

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

// 这一批断言的对象就是地址本身，所以把它渲染出来读。
function Address() {
  return <output data-testid="address">{useLocation().search}</output>;
}

function renderPage(entry: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/subscriptions/:subscriptionId" element={<><SubscriptionDetailPage /><Address /></>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

// 同一集在包里有两个版本时才需要下拉。它不进公共 preview——那会打乱各用例的计数。
const multiPreview = {
  ...preview,
  rows: [
    ...preview.rows,
    {
      taskId: "task-87",
      season: 1,
      episode: 87,
      title: null,
      status: "matched",
      fileId: "fid-87-4k",
      fileName: "吞噬星空.S01E87.2160p.60fps.mp4",
      path: "吞噬星空/4K 60帧/吞噬星空.S01E87.2160p.60fps.mp4",
      size: 5368709120,
      note: null,
      selected: false,
      options: [
        {
          fileId: "fid-87-4k",
          name: "吞噬星空.S01E87.2160p.60fps.mp4",
          size: 5368709120,
          path: "吞噬星空/4K 60帧/吞噬星空.S01E87.2160p.60fps.mp4",
        },
        {
          fileId: "fid-87-1080",
          name: "吞噬星空.S01E87.1080p.mp4",
          size: 1073741824,
          path: "吞噬星空/1080P/吞噬星空.S01E87.1080p.mp4",
        },
      ],
    },
  ],
};

function scanning(payload: unknown) {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/pack/scan/")) {
      return response({ state: "succeeded", progress: {}, detail: "", error: null, preview: payload });
    }
    if (url.includes("/pack/scan")) return response({ jobId: "job:scan-1" }, 202);
    if (url.includes("/pack/commit")) return response({ episodeCount: 1, fileCount: 1 });
    return response(waitingDetail);
  });
}

describe("手动补集", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each([["failed", "原文件已变化"], ["succeeded", "2 集已入库。"]])("补集回执 %s 按实际结果展示", async (state, message) => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) =>
      response(String(input).includes("/pack/operations/")
        ? { transferId: "pack-1", episodeCount: 2, state, error: state === "failed" ? message : null }
        : waitingDetail)));
    renderPage("/subscriptions/sub-1?action=pack&packOp=03ce0437-8ec7-40d7-b774-74fc94854214");
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByText(/已排队转存/)).not.toBeInTheDocument();
  });

  it("只有原授权号而没有扫描号时也只读核对，不出现新扫描入口", async () => {
    const id = "03ce0437-8ec7-40d7-b774-74fc94854214";
    const requests: { url: string; method: string }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/pack/")) {
        requests.push({ url, method: init?.method || "GET" });
        if (url.endsWith("/operations/"+id)) return response({ transferId: "pack-1", episodeCount: 2 });
      }
      return response(waitingDetail);
    }));
    renderPage("/subscriptions/sub-1?action=pack&packOp="+id);
    expect(await screen.findByRole("link", { name: "查看获取批次" })).toHaveAttribute("href", "/resources/transfers/pack-1");
    expect(screen.queryByRole("button", { name: "开始扫描" })).not.toBeInTheDocument();
    expect(requests).toEqual([{ url: "/api/v1/subscriptions/sub-1/pack/operations/"+id, method: "GET" }]);
    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    fireEvent.click(await screen.findByRole("button", { name: "核对上次补集" }));
    await screen.findByRole("link", { name: "查看获取批次" });
    fireEvent.click(screen.getByRole("button", { name: "完成" }));
    expect(await screen.findByRole("link", { name: "查看本次获取批次" })).toHaveAttribute("href", "/resources/transfers/pack-1");
    expect(screen.getByTestId("address")).toHaveTextContent("packBatch=pack-1");
    expect(screen.getByTestId("address")).not.toHaveTextContent("packOp=");
    expect(requests.every(call=>call.method==="GET" && call.url.endsWith("/operations/"+id))).toBe(true);
  });

  it("没有等待资源的集时不提供补集入口", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response({
      ...waitingDetail,
      episodes: [{ season: 1, episode: 84, status: "completed", taskId: "task-84" }],
    })));

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S01E84")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "更多操作" }));
    expect(screen.queryByRole("menuitem", { name: "手动补集" })).not.toBeInTheDocument();
  });

  it("贴链接扫描后按预览表提交，季号不明的一集默认不收", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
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
    fireEvent.click(await screen.findByRole("button", { name: "更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "手动补集" }));
    const dialog = await screen.findByRole("dialog", { name: "手动补集 · 还缺 2 集" });
    expect(dialog).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("分享链接"), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));

    // 季号不明的那一集默认不勾，所以按钮上的数字是 1 而不是 2。
    const commit = await screen.findByRole("button", { name: "转存选中的 1 集" });
    expect(screen.getByLabelText("选中 S01E85")).toBeChecked();
    expect(screen.getByLabelText("选中 S01E86")).not.toBeChecked();
    expect(screen.getByText("文件名没写季号，请确认是否属于这一季")).toBeInTheDocument();

    fireEvent.click(commit);

    await screen.findByText("已收到转存回执");
    const request = fetchMock.mock.calls.find(([input]) => String(input).includes("/pack/commit"));
    expect(request?.[0]).toContain("/api/v1/subscriptions/sub-1/pack/commit");
    expect(JSON.parse(String((request?.[1] as RequestInit).body))).toEqual({
      operationId: expect.stringMatching(/^[0-9a-f-]{36}$/),
      scanId: "job:scan-1",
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

    fireEvent.change(await screen.findByLabelText("分享链接"), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));

    fireEvent.click(await screen.findByLabelText("选中 S01E86"));
    fireEvent.click(screen.getByRole("button", { name: "转存选中的 2 集" }));

    await screen.findByText("已收到转存回执");
    const request = fetchMock.mock.calls.find(([input]) => String(input).includes("/pack/commit"));
    const body = JSON.parse(String((request?.[1] as RequestInit).body)) as {
      selections: Array<{ taskId: string }>;
    };
    expect(body.selections.map((item) => item.taskId)).toEqual(["task-85", "task-86"]);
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

    fireEvent.change(await screen.findByLabelText("分享链接"), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));

    expect(await screen.findByText("分享需要访问码")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "换个链接" }));
    expect(screen.getByLabelText("分享链接")).toBeInTheDocument();
  });
  // 扫描是分钟级的 115 目录读取，还占着账号速率预算。它以前活在组件 state 里，
  // 关掉弹窗就没了，而任务中心并不渲染这张核对表——那次扫描只能重来一遍。
  it("扫描号写进地址，关闭弹窗清除扫描参数", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/pack/scan/")) {
        return response({ state: "succeeded", progress: {}, detail: "", error: null, preview });
      }
      if (url.includes("/pack/scan")) return response({ jobId: "job:scan-1" }, 202);
      return response(waitingDetail);
    }));

    renderPage("/subscriptions/sub-1?action=pack");

    fireEvent.change(await screen.findByLabelText("分享链接"), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));
    await screen.findByRole("button", { name: "转存选中的 1 集" });
    expect(screen.getByTestId("address")).toHaveTextContent("scan=job%3Ascan-1");

    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(screen.getByTestId("address")).not.toHaveTextContent("scan=");
  });

  // 扫描花掉的是账号的 115 速率预算，可它以前只认自己刚写下的那个 ?scan=：走开
  // 一次就再也回不去——作业还在跑，只是没有门。
  it("上一次没挑完的扫描留一扇门", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/pack/scan/")) {
        return response({ state: "succeeded", progress: {}, detail: "", error: null, preview });
      }
      if (url.endsWith("/pack/scan")) {
        return response({
          scan: {
            jobId: "job:scan-1",
            state: "succeeded",
            remainingCount: 2,
            url: "https://115.com/s/pack",
          },
        });
      }
      return response(waitingDetail);
    }));

    renderPage("/subscriptions/sub-1?action=pack");

    expect(await screen.findByText("上次扫描还有 2 集没挑，不用再读一遍目录。")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "接着挑" }));

    expect(await screen.findByRole("button", { name: "转存选中的 1 集" })).toBeInTheDocument();
    expect(screen.getByTestId("address")).toHaveTextContent("scan=job%3Ascan-1");
  });

  it("转存成功后扫描号从地址里消失", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/pack/scan/")) {
        return response({ state: "succeeded", progress: {}, detail: "", error: null, preview });
      }
      if (url.includes("/pack/scan")) return response({ jobId: "job:scan-1" }, 202);
      if (url.includes("/pack/commit")) return response({ episodeCount: 1, fileCount: 1 });
      return response(waitingDetail);
    }));

    renderPage("/subscriptions/sub-1?action=pack");

    fireEvent.change(await screen.findByLabelText("分享链接"), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));
    fireEvent.click(await screen.findByRole("button", { name: "转存选中的 1 集" }));

    await screen.findByText("已收到转存回执");
    // 成功提示和地址栏是两次 setState，中间还夹着一次列表刷新。断言不能假定它
    // 们落在同一次提交里——偶尔不落，这个用例就无缘无故红一次。
    await waitFor(() => {
      expect(screen.getByTestId("address")).not.toHaveTextContent("scan=");
    });
  });

  it("等着的时候显示真进度，并且能取消", async () => {
    let cancelled = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/cancel")) { cancelled = true; return response({ id: "scan-1", state: "cancelled" }); }
      if (url.includes("/pack/scan/")) {
        return cancelled
          ? response({ state: "cancelled", progress: {}, detail: null, error: null, preview: null })
          : response({
            state: "running", progress: {},
            detail: "正在读取分享目录（已看过 18 个目录 / 312 个文件）",
            error: null, preview: null,
          });
      }
      if (url.includes("/pack/scan")) return response({ jobId: "job:scan-1" }, 202);
      return response(waitingDetail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1?action=pack");

    fireEvent.change(await screen.findByLabelText("分享链接"), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));

    // 进度那句话本身就是这一屏的主文案，不再是「正在加载…」下面的一行小字。
    expect(await screen.findByText("正在读取分享目录（已看过 18 个目录 / 312 个文件）")).toBeInTheDocument();
    expect(screen.queryByText("正在加载…")).not.toBeInTheDocument();
    expect(screen.getByText(/关掉这个窗口不会打断它/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "取消扫描" }));

    expect(await screen.findByText("扫描已取消")).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/v1/jobs/job%3Ascan-1/cancel"))).toBe(true);
  });

  it("地址里的扫描号已经失效时留一个出口", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/pack/scan/")) return response({ detail: "扫描作业不存在" }, 404);
      return response(waitingDetail);
    }));

    renderPage("/subscriptions/sub-1?action=pack&scan=job%3Agone");

    fireEvent.click(await screen.findByRole("button", { name: "换个链接" }));
    expect(screen.getByLabelText("分享链接")).toBeInTheDocument();
  });

  // showModal() 会在 React 的 autoFocus 之后把焦点重新收走，落到头部的 ✕ 上——
  // 打开一个「贴链接」的弹窗，焦点却在关闭按钮上。
  it("打开就能直接贴链接，焦点不落在关闭按钮上", async () => {
    vi.stubGlobal("fetch", scanning(preview));

    renderPage("/subscriptions/sub-1?action=pack");

    const field = await screen.findByLabelText("分享链接");
    await waitFor(() => expect(field).toHaveFocus());
  });

  // 候选之间共有的目录前缀区分不了任何东西，写进下拉只会把差别挤出可视区。
  it("下拉里只留候选之间真正不一样的那一段", () => {
    expect(optionLabels([
      { fileId: "a", name: "a.mp4", size: 1, path: "吞噬星空/4K 60帧/S01E87.2160p.mp4" },
      { fileId: "b", name: "b.mp4", size: 1, path: "吞噬星空/1080P/S01E87.1080p.mp4" },
    ])).toEqual(["4K 60帧/S01E87.2160p.mp4", "1080P/S01E87.1080p.mp4"]);
    // 同一个目录里的两个版本，剩下的正好是文件名。
    expect(optionLabels([
      { fileId: "a", name: "a.mp4", size: 1, path: "吞噬星空/Season 1/S01E87.2160p.mp4" },
      { fileId: "b", name: "b.mp4", size: 1, path: "吞噬星空/Season 1/S01E87.1080p.mp4" },
    ])).toEqual(["S01E87.2160p.mp4", "S01E87.1080p.mp4"]);
  });

  it("主显文件名，完整路径退到 title 上", async () => {
    vi.stubGlobal("fetch", scanning(multiPreview));

    renderPage("/subscriptions/sub-1?action=pack");

    fireEvent.change(await screen.findByLabelText("分享链接"), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));

    const name = await screen.findByText("吞噬星空 S01E85 4K.mp4");
    expect(name).toHaveAttribute("title", "吞噬星空/S01E85 4K.mp4");

    // 有两个版本的那一集给下拉，选项文本是版本差异而不是整条路径。
    const picker = screen.getByLabelText("S01E87 的版本");
    expect(picker).toHaveValue("fid-87-4k");
    expect(within(picker).getByText("5.0 GB · 4K 60帧/吞噬星空.S01E87.2160p.60fps.mp4")).toBeInTheDocument();
    expect(within(picker).getByText("1.0 GB · 1080P/吞噬星空.S01E87.1080p.mp4")).toBeInTheDocument();
  });

  // 一次对上十几集时，一集一集点过去太笨。
  it("能一次全选和一次清空", async () => {
    vi.stubGlobal("fetch", scanning(multiPreview));

    renderPage("/subscriptions/sub-1?action=pack");

    fireEvent.change(await screen.findByLabelText("分享链接"), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));

    await screen.findByRole("button", { name: "转存选中的 1 集" });
    fireEvent.click(screen.getByRole("button", { name: "全选可选的 3 集" }));
    expect(await screen.findByRole("button", { name: "转存选中的 3 集" })).toBeInTheDocument();
    expect(screen.getByLabelText("选中 S01E86")).toBeChecked();

    fireEvent.click(screen.getByRole("button", { name: "取消选择" }));
    expect(await screen.findByRole("button", { name: "转存选中的 0 集" })).toBeDisabled();
  });

  // 十行里九行都写「已对上」，那个徽章就不再是信息了。
  it("状态徽章只留给例外行", async () => {
    vi.stubGlobal("fetch", scanning(multiPreview));

    renderPage("/subscriptions/sub-1?action=pack");

    fireEvent.change(await screen.findByLabelText("分享链接"), {
      target: { value: "https://115.com/s/pack" },
    });
    fireEvent.click(screen.getByRole("button", { name: "开始扫描" }));

    expect(await screen.findByText("季号不明")).toBeInTheDocument();
    expect(screen.queryByText("已对上")).not.toBeInTheDocument();
  });
});

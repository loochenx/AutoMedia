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

const detail = {
  id: "sub-1",
  title: "将夜 第二季",
  enabled: true,
  episodes: [
    { season: 2, episode: 5, status: "completed", taskId: "task-5" },
    { season: 2, episode: 6, status: "awaiting_selection", taskId: "task-6", canSelectCandidate: true },
    { season: 2, episode: 7, status: "not_aired", taskId: "task-7" },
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

describe("订阅详情的分集定位", () => {
  // Vitest runs without `globals`, so React Testing Library never registers its
  // own auto-cleanup: without this the previous test's markup stays in the
  // document and queries match it instead of the fresh render.
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("按任务链接带来的 episode 参数高亮并滚动到该集", async () => {
    // jsdom has no layout, so scrollIntoView is not defined on Element.
    const scrollIntoView = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async () => response(detail)));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    });

    const { container } = renderPage("/subscriptions/sub-1?episode=2x6");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    const focused = container.querySelectorAll(".episode.is-focused");
    expect(focused).toHaveLength(1);
    expect(focused[0].getAttribute("data-episode")).toBe("2x6");
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("没有 episode 参数时不高亮也不滚动", async () => {
    const scrollIntoView = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async () => response(detail)));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    });

    const { container } = renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    expect(container.querySelectorAll(".episode.is-focused")).toHaveLength(0);
    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it("在已定位的分集上点选源不再重复滚动", async () => {
    const scrollIntoView = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/candidates")) return response([]);
      return response(detail);
    }));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    });

    renderPage("/subscriptions/sub-1?episode=2x6");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "选源" }));
    expect(await screen.findByRole("dialog", { name: "为 S02E06 选择资源" })).toBeInTheDocument();
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("关闭候选弹窗后保留分集定位", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/candidates")) return response([]);
      return response(detail);
    }));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: vi.fn(),
      configurable: true,
      writable: true,
    });

    const { container } = renderPage("/subscriptions/sub-1?episode=2x6&task=task-6&action=candidates");

    expect(await screen.findByRole("dialog", { name: "为 S02E06 选择资源" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(container.querySelectorAll(".episode.is-focused")).toHaveLength(1);
  });

  it("候选为空时仍可从资源库刷新", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/candidates")) return response([]);
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: vi.fn(),
      configurable: true,
      writable: true,
    });

    renderPage("/subscriptions/sub-1?episode=2x6&task=task-6&action=candidates");

    // 空列表恰恰是最需要刷新的时候，所以这个按钮不跟着「检测分享链接」一起隐藏。
    expect(await screen.findByText("暂无候选资源")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "检测分享链接" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "从资源库刷新" }));

    await screen.findByText("候选已刷新");
    const refresh = fetchMock.mock.calls.find(([input]) => String(input).includes("/candidates/refresh"));
    expect(refresh?.[0]).toContain("/api/v1/tasks/task-6/candidates/refresh");
  });

  it("等待资源的分集给的是重新匹配，不是打不开东西的选源", async () => {
    const waiting = {
      ...detail,
      episodes: [
        { season: 2, episode: 8, status: "waiting_resource", taskId: "task-8", canResearch: true },
      ],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/candidates/refresh")) return response({ candidateCount: 0 });
      return response(waiting);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S02E08")).toBeInTheDocument();
    // 等待资源就是「一条候选都没匹配到」，那里的选源只能打开一个空列表。
    expect(screen.queryByRole("button", { name: "选源" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重新匹配" }));

    // 仍然没匹配到时要照直说，不能报一句「已刷新」了事。
    await screen.findByText("资源库里仍没有覆盖这一集的资源");
    const refresh = fetchMock.mock.calls.find(([input]) => String(input).includes("/candidates/refresh"));
    expect(refresh?.[0]).toContain("/api/v1/tasks/task-8/candidates/refresh");
  });

  it("对不上文件的那一集可以指认包里的文件", async () => {
    const blocked = {
      ...detail,
      episodes: [{
        season: 2, episode: 9, status: "failed", taskId: "task-9",
        canRetry: true, canConfirmFile: true,
      }],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/transfer-files")) {
        return response({ files: [
          { fileId: "f2", name: "一念永恒.S03E02.mkv", size: 900 },
          { fileId: "f1", name: "一念永恒.S03E01.mkv", size: 300 },
        ] });
      }
      return response(blocked);
    });
    vi.stubGlobal("fetch", fetchMock);
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: vi.fn(), configurable: true, writable: true,
    });

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S02E09")).toBeInTheDocument();
    // 指认排在重试前面：包已经收回来了，看一眼文件名往往当场就能定夺。
    fireEvent.click(screen.getByRole("button", { name: "指认文件" }));
    expect(await screen.findByRole("dialog", { name: "为 S02E09 指认文件" })).toBeInTheDocument();
    expect(await screen.findByText("一念永恒.S03E02.mkv")).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: "就是这个" })[0]);
    await screen.findByText("已指认文件，正在整理入库");
    const confirmed = fetchMock.mock.calls.find(([input]) => String(input).includes("/confirm-file"));
    expect(confirmed?.[0]).toContain("/api/v1/tasks/task-9/confirm-file");
    expect(JSON.parse(String(confirmed?.[1]?.body))).toEqual({ fileId: "f2" });
  });

  it("发布组季号对照要摆出依据，应用之前先说清楚它会放行什么", async () => {
    const alias = {
      publisherSeason: 3,
      segments: [
        { publisherFrom: 1, publisherTo: 59, tmdbSeason: 1, tmdbEpisodeFrom: 107, episodeSpan: 59 },
      ],
      state: "active",
      applied: false,
      source: "tmdb_group",
      summary: "发布组第 3 季 → TMDB 第 1 季第 107 集起（59 集）",
      reason: "发布日期与播出日期逐条对上，且没有第二个说得通的方案",
      basis: "剧集组第 3 段「质子篇」",
      matches: [{ days: 2 }, { days: 1 }, { days: 1 }],
      alternatives: [],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/season-aliases")) return response({ aliases: [alias] });
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(
      await screen.findByText("发布组第 3 季 → TMDB 第 1 季第 107 集起（59 集）"),
    ).toBeInTheDocument();
    expect(screen.getByText("依据：剧集组第 3 段「质子篇」")).toBeInTheDocument();
    expect(screen.getByText("3 份资源的发布日期与播出日期分别差 2 / 1 / 1 天")).toBeInTheDocument();
    // 判定归判定：还没点之前说的是「待应用」，不是「已生效」。
    expect(screen.getByText("证据充分，待应用")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "应用到资源库" }));
    await screen.findByText("已应用，等资源的任务下一轮就能选到源");
    const applied = fetchMock.mock.calls.find(([input]) => String(input).includes("/apply"));
    expect(applied?.[0]).toContain("/api/v1/subscriptions/sub-1/season-aliases/3/apply");
  });

  it("一个发布组季号跨了两个 TMDB 季时，说清楚应用是整季一起的", async () => {
    const alias = {
      publisherSeason: 1,
      segments: [
        { publisherFrom: 1, publisherTo: 15, tmdbSeason: 1, tmdbEpisodeFrom: 1, episodeSpan: 15 },
        { publisherFrom: 16, publisherTo: 30, tmdbSeason: 2, tmdbEpisodeFrom: 1, episodeSpan: 15 },
      ],
      state: "active",
      applied: false,
      source: "tmdb_group",
      summary:
        "发布组第 1 季：第 1–15 集 → TMDB 第 1 季第 1 集起；第 16–30 集 → TMDB 第 2 季第 1 集起",
      reason: "发布日期与播出日期逐条对上，且没有第二个说得通的方案",
      basis: "集号是全剧连续编号，按 TMDB 2 季的长度顺着排下来",
      matches: [{ days: 1 }, { days: 2 }],
      alternatives: [],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/season-aliases")) return response({ aliases: [alias] });
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText(alias.summary)).toBeInTheDocument();
    expect(
      screen.getByText("这一季在 TMDB 上跨了 2 季，应用时整季一起生效"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "应用到资源库" }));
    await screen.findByText("已应用，等资源的任务下一轮就能选到源");
    const applied = fetchMock.mock.calls.find(([input]) => String(input).includes("/apply"));
    expect(applied?.[0]).toContain("/api/v1/subscriptions/sub-1/season-aliases/1/apply");
  });

  it("页头收起归档，确认后才发出删除请求", async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => response(detail));
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "归档" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "归档" }));

    // 菜单项只是把问题摆到页面上，请求要等确认按钮。
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);
    fireEvent.click(await screen.findByRole("button", { name: "归档" }));

    await screen.findByText("已归档");
    const archive = fetchMock.mock.calls.find(([, init]) => init?.method === "DELETE");
    expect(archive?.[0]).toContain("/api/v1/subscriptions/sub-1");
  });
  it("同族条目默认不绑，放行是人点的", async () => {
    const siblings = [
      {
        tmdbId: 292312, title: "完美世界合集篇", firstAirDate: "2026-03-01",
        marker: "合集篇", state: "blocked", source: "tmdb_search", usedForDates: false,
      },
      {
        tmdbId: 331477, title: "完美世界", firstAirDate: "2021-01-01",
        marker: "", state: "duplicate", source: "tmdb_search", usedForDates: true,
      },
    ];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/tmdb-siblings")) return response({ siblings });
      if (String(input).includes("/season-aliases")) return response({ aliases: [] });
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("完美世界合集篇")).toBeInTheDocument();
    expect(screen.getByText("默认不绑")).toBeInTheDocument();
    // 合集篇把好几集压成一集，进得了名单也当不了日期表。
    expect(screen.getByText("集号和本剧对不上，只用来挡资源")).toBeInTheDocument();
    // 同名重复条目不参与拦截，也就没什么可放行的。
    expect(screen.getByText("同名重复条目，不参与拦截")).toBeInTheDocument();
    expect(screen.getByText("播出日期可以用来推算季号对照")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "放行" })).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "放行" }));
    await screen.findByText("已放行，这个条目的资源可以归入本订阅");
    const allowed = fetchMock.mock.calls.find(([input]) =>
      String(input).includes("/tmdb-siblings/292312"));
    expect(allowed?.[0]).toContain("/api/v1/subscriptions/sub-1/tmdb-siblings/292312");
    expect(JSON.parse(String(allowed?.[1]?.body))).toEqual({ state: "allowed" });
  });

  it("放行过的条目不该再被说成「只用来挡资源」", async () => {
    // 挡资源和配日期表是两条独立的轴。放行掉一个没有同族标记的条目之后，它谁也
    // 不挡了，可从前那句提示只看 usedForDates，于是「已放行」底下跟着一句
    // 「只用来挡资源」，自相矛盾。
    const siblings = [
      {
        tmdbId: 288500, title: "遮天大帝", firstAirDate: "2024-01-01",
        marker: "", state: "allowed", source: "tmdb_search", usedForDates: false,
      },
      {
        tmdbId: 303820, title: "遮天 年番", firstAirDate: "2023-07-26",
        marker: "年番", state: "blocked", source: "tmdb_search", usedForDates: true,
      },
    ];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/tmdb-siblings")) return response({ siblings });
      if (String(input).includes("/season-aliases")) return response({ aliases: [] });
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("遮天大帝")).toBeInTheDocument();
    expect(screen.getByText("已放行，资源可归入本订阅")).toBeInTheDocument();
    expect(screen.getByText("集号和本剧对不上，不参与季号对照")).toBeInTheDocument();
    expect(screen.queryByText("集号和本剧对不上，只用来挡资源")).toBeNull();
    // 反过来，「年番」两件事都干，一句话得都说到。
    expect(
      screen.getByText("既挡资源，播出日期也可以用来推算季号对照"),
    ).toBeInTheDocument();
  });

  it("季号对照说得出它的日期是从哪个同族条目来的", async () => {
    const alias = {
      publisherSeason: 2,
      sourceTmdbId: 326935,
      sourceTitle: "斩神 第2季",
      segments: [
        { publisherFrom: 1, publisherTo: 12, tmdbSeason: 1, tmdbEpisodeFrom: 16, episodeSpan: 12 },
      ],
      state: "active",
      applied: false,
      source: "tmdb_sibling",
      summary: "发布组第 2 季 → TMDB 第 1 季第 16 集起（12 集）",
      reason: "发布日期与播出日期逐条对上，且没有第二个说得通的方案",
      basis: "同族条目《斩神 第2季》(326935)的第 1 集，按播出日期对到本条目 S01E16",
      matches: [{ days: 1 }, { days: 2 }],
      alternatives: [],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/tmdb-siblings")) return response({ siblings: [] });
      if (String(input).includes("/season-aliases")) return response({ aliases: [alias] });
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText(alias.summary)).toBeInTheDocument();
    expect(screen.getByText(/同族条目《斩神 第2季》（TMDB 326935）/)).toBeInTheDocument();
    expect(screen.getByText(/集号仍然记在本订阅的坐标下/)).toBeInTheDocument();
  });
});

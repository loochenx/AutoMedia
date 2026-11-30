import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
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
  tmdbId: 79008,
  kind: "tv",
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

async function openSubscriptionSettings() {
  const panel = (await screen.findByText("订阅设置与资源状态")).closest("details")!;
  panel.open = true;
  fireEvent(panel, new Event("toggle"));
}

/** 剧集映射收进了更多菜单，看它得先点开。 */
async function openMapping() {
  fireEvent.click(await screen.findByRole("button", { name: "更多操作" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "剧集映射" }));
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

    // 空列表恰恰是最需要刷新的时候，所以这个按钮不跟着「检测链接有效性」一起隐藏。
    expect(await screen.findByText("暂无候选资源")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "检测链接有效性" })).not.toBeInTheDocument();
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
        return response({ recovery: {
          taskVersion: "task-v1", transferVersion: "transfer-v1", status: "ready",
          reason: "可复用原转存文件；恢复前会重新核对文件", suggestedFileId: "f2",
        }, files: [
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
    await screen.findByText("文件已确认，整理中");
    const confirmed = fetchMock.mock.calls.find(([input]) => String(input).includes("/confirm-file"));
    expect(confirmed?.[0]).toContain("/api/v1/tasks/task-9/confirm-file");
    expect(JSON.parse(String(confirmed?.[1]?.body))).toEqual({ fileId: "f2", taskVersion: "task-v1", transferVersion: "transfer-v1" });
  });

  it("库存已有原文件时核验收编，携带资产版本且不再整理", async () => {
    const existing = { ...detail, episodes: [{season: 2, episode: 9, status: "failed", taskId: "task-9", canConfirmFile: true}] };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/transfer-files")) return response({files: [], recovery: {
        status: "adopt_existing", reason: "库存已有对应文件", taskVersion: "task-v1", transferVersion: "transfer-v1",
        suggestedFileId: "original-file", localAssetId: "asset-original", localAssetVersionId: "version-original",
      }});
      return response(existing);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage("/subscriptions/sub-1");
    fireEvent.click(await screen.findByRole("button", { name: "指认文件" }));
    fireEvent.click(await screen.findByRole("button", { name: "核验并收编已有文件" }));
    await screen.findByText("已核验并收编");
    const adopted = fetchMock.mock.calls.find(([input]) => String(input).includes("/adopt-existing"));
    expect(JSON.parse(String(adopted?.[1]?.body))).toEqual({fileId: "original-file", taskVersion: "task-v1", transferVersion: "transfer-v1", assetId: "asset-original", assetVersionId: "version-original"});
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/confirm-file"))).toBe(false);
  });

  it("原转存缺少本集时可以带着原任务版本逐集换源", async () => {
    const mismatch = { ...detail, episodes: [{
      season: 2, episode: 9, status: "failed", taskId: "task-9", canConfirmFile: true,
    }] };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/transfer-files")) return response({
        files: [], recovery: { status: "choose_file", reason: "未收到本集",
          canReplaceSource: true, taskVersion: "task-v1", transferVersion: "transfer-v1" },
      });
      if (String(input).includes("/replace-source")) return response({ id: "task-new", state: "pending_search" });
      return response(mismatch);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage("/subscriptions/sub-1");
    fireEvent.click(await screen.findByRole("button", { name: "指认文件" }));
    fireEvent.click(await screen.findByRole("button", { name: "换源补集" }));
    await screen.findByText("已排队重新找源");
    const submitted = fetchMock.mock.calls.find(([input]) => String(input).endsWith("/tasks/task-9/replace-source"));
    expect(JSON.parse(String(submitted?.[1]?.body))).toEqual({ taskVersion: "task-v1", transferVersion: "transfer-v1" });
  });

  it("超时任务只能核对原目录，不会因此重新提交转存", async () => {
    const pending = { ...detail, episodes: [{
      season: 2, episode: 9, status: "failed", taskId: "task-9", canRetry: false,
      canConfirmFile: false, failure: { code: "transfer_timeout", message: "原下载结果待核实" },
    }] };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/transfer-files?verify=true")) return response({
        files: [], recovery: { status: "reconcile", reason: "核对原结果" },
        remoteCheck: { directoryCount: 2, fileCount: 3, reason: "原远端提交结果仍需核实", providerSubmissionConfirmed: false },
      });
      return response(pending);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage("/subscriptions/sub-1");
    fireEvent.click(await screen.findByRole("button", { name: "核对原文件" }));
    expect(await screen.findByText("原远端提交结果仍需核实")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "就是这个" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "换源补集" })).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/confirm-file"))).toBe(false);
  });

  it("剧集映射把每条对照挂在算出它的那个 TMDB 条目底下", async () => {
    // 「这条对照的日期来自同族条目《…》」从前是写在卡片里的一句话。按条目分组
    // 之后位置本身就把出处说完了，那句话不用再写第二遍。
    const own = {
      publisherSeason: 3,
      sourceTmdbId: null,
      segments: [
        { publisherFrom: 1, publisherTo: 59, tmdbSeason: 1, tmdbEpisodeFrom: 107, episodeSpan: 59 },
      ],
      state: "active",
      applied: true,
      source: "tmdb_group",
      summary: "发布组第 3 季 → TMDB 第 1 季第 107 集起（59 集）",
      reason: null,
      basis: "剧集组第 3 段「质子篇」",
      matches: [{ days: 2 }, { days: 1 }, { days: 1 }],
      alternatives: [],
    };
    const borrowed = {
      ...own,
      publisherSeason: 4,
      sourceTmdbId: 326935,
      sourceTitle: "斩神 第2季",
      source: "tmdb_sibling",
      summary: "发布组第 4 季 → TMDB 第 1 季第 16 集起（12 集）",
      basis: "同族条目《斩神 第2季》(326935)的第 1 集，按播出日期对到本条目 S01E16",
      matches: [{ days: 1 }],
    };
    const siblings = [{
      tmdbId: 326935, title: "斩神 第2季", firstAirDate: "2026-01-01",
      marker: "", state: "blocked", source: "manual", usedForDates: true,
      seasons: [{ season: 1, episodeCount: 12 }],
      posterURL: "https://image.tmdb.org/t/p/w200/sibling.jpg",
    }];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/reject")) {
        return response({ rejectedCount: 1 });
      }
      if (String(input).includes("/season-aliases")) {
        return response({
          aliases: [own, borrowed],
          siblings,
          self: { tmdbId: 79008, title: "将夜 第二季", seasons: [{ season: 1, episodeCount: 200 }] },
          probe: { lastRunAt: "2026-09-06T10:00:00Z" },
        });
      }
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");
    await screen.findByText("S02E06");
    await openMapping();

    await waitFor(() => expect(document.querySelectorAll(".mapping-entry")).toHaveLength(2));
    const entries = document.querySelectorAll(".mapping-entry");
    // 本剧恒在第一行：所有映射的坐标都记在它的号下面。「本订阅」是个标签，
    // 不跟在标题后面，也不摆映射状态和按钮。
    expect(entries[0].querySelector("strong")?.textContent).toBe("将夜 第二季");
    expect(entries[0].querySelector(".candidate-actions")?.textContent).toBe("本订阅");
    expect(entries[0].querySelectorAll("button")).toHaveLength(0);
    // 第二行是编号结构，两行并排才看得出「差在哪」。
    expect(entries[0].textContent).toContain("TMDB 79008 · 共一季 · S01E200");
    expect(entries[1].textContent).toContain("斩神 第2季 · 首播 2026-01-01");
    expect(entries[1].textContent).toContain("TMDB 326935 · 共一季 · S01E12");
    // 海报是三条同名条目之间唯一能一眼分开的东西。
    expect(
      entries[1].querySelector(".mapping-poster img")?.getAttribute("src"),
    ).toBe("https://image.tmdb.org/t/p/w200/sibling.jpg");

    // 底下拆出来的具体落点（segments/summary）仍是词典的内部结构，一个字都不
    // 摆到人眼前；但本订阅这行的别名依据（basis）是给人看的一句话，理应显示。
    expect(document.body.textContent).not.toContain("发布组第 3 季");
    expect(document.body.textContent).not.toContain("TMDB 第 1 季第 107 集起");
    expect(document.body.textContent).not.toContain("份资源的发布日期与播出日期");
    expect(screen.getByText("别名：剧集组第 3 段「质子篇」")).toBeInTheDocument();
    // 算完就生效，没有「等你应用」这一档，界面上也搜不到「应用」二字。
    expect(screen.getAllByText("已作为别名映射")).toHaveLength(1);
    expect(document.body.textContent).not.toContain("应用");
    expect(screen.queryByRole("button", { name: "应用到资源库" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "这是错的" }));
    await screen.findByText("已标记为错误");
    const rejected = fetchMock.mock.calls.find(([input]) => String(input).includes("/reject"));
    // 按条目走，不按季号：路径上那个号是「按谁的编号来」的那个谁。
    expect(rejected?.[0]).toContain("/api/v1/subscriptions/sub-1/episode-mapping/326935/reject");
  });

  it("本订阅靠剧集组算别名时给出依据和切换口子，同族条目落点一致只显示「一致」", async () => {
    // sameAs 里带着 331477：它算出来的落点和本订阅这条剧集组别名完全一样，
    // 不用再单占一条别名，那一行只显示「与本订阅剧集组一致」。
    const own = {
      publisherSeason: 3, sourceTmdbId: null, state: "active", applied: true,
      basis: "TMDB 剧集组「分季（Seasons）」", sameAs: [331477],
    };
    const siblings = [{
      tmdbId: 331477, title: "一念永恒", firstAirDate: "2020-08-12",
      marker: "", state: "duplicate", source: "tmdb_search", usedForDates: true,
    }];
    const groups = [{ id: "group-1", name: "分季（Seasons）", episodeCount: 200 }];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/season-aliases/group")) {
        return response({ jobId: "job-group", state: "queued", deduplicated: false });
      }
      if (String(input).includes("/season-aliases")) {
        return response({
          aliases: [own],
          siblings,
          self: {
            tmdbId: 79008, title: "将夜 第二季", seasons: [],
            groups, groupId: "group-1", groupChosenBy: "auto", groupReason: null,
          },
          probe: { lastRunAt: "2026-09-06T10:00:00Z" },
        });
      }
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");
    await screen.findByText("S02E06");
    await openMapping();

    await openSubscriptionSettings();
    expect(await screen.findByText("别名：TMDB 剧集组「分季（Seasons）」")).toBeInTheDocument();
    const select = screen.getByRole("combobox", { name: "本订阅的剧集组" }) as HTMLSelectElement;
    expect(select.value).toBe("group-1");

    await waitFor(() => expect(document.querySelectorAll(".mapping-entry")).toHaveLength(2));
    const entries = document.querySelectorAll(".mapping-entry");
    expect(entries[1].textContent).toContain("与本订阅剧集组一致");
    // 一致就不用再点了：既不用推翻，也不用重新映射。
    expect(entries[1].querySelectorAll("button")).toHaveLength(0);

    fireEvent.change(select, { target: { value: "" } });
    await screen.findByText("已停用剧集组，正在重新推算别名");
    const call = fetchMock.mock.calls.find(([input]) => String(input).includes("/season-aliases/group"));
    expect(call?.[0]).toContain("/api/v1/subscriptions/sub-1/season-aliases/group");
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ groupId: null });
  });

  it("剧集组分不清时，本订阅那一行说明为什么", async () => {
    const groups = [
      { id: "group-1", name: "分季（Seasons）", episodeCount: 200 },
      { id: "group-2", name: "别名（Alternate）", episodeCount: 200 },
    ];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/season-aliases")) {
        return response({
          aliases: [], siblings: [],
          self: {
            tmdbId: 79008, title: "将夜 第二季", seasons: [],
            groups, groupId: null, groupChosenBy: null,
            groupReason: "剧集组「分季（Seasons）」和「别名（Alternate）」都对得上资源的发布日期，分不开",
          },
          probe: { lastRunAt: "2026-09-06T10:00:00Z" },
        });
      }
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");
    await screen.findByText("S02E06");
    await openMapping();

    expect(await screen.findByText(
      "编号与 TMDB 一致，不需要别名；"
        + "剧集组「分季（Seasons）」和「别名（Alternate）」都对得上资源的发布日期，分不开",
    )).toBeInTheDocument();
    const select = screen.getByRole("combobox", { name: "本订阅的剧集组" }) as HTMLSelectElement;
    expect(select.value).toBe("");
  });

  it("详情页摘要把本订阅别名和同族已映射的条目分开说", async () => {
    const own = {
      publisherSeason: 3, sourceTmdbId: null, state: "active", applied: true,
      basis: "TMDB 剧集组「分季（Seasons）」",
    };
    const sibling = {
      publisherSeason: 4, sourceTmdbId: 326935, sourceTitle: "斩神 第2季",
      state: "active", applied: true,
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/season-aliases")) {
        return response({
          aliases: [own, sibling],
          siblings: [{
            tmdbId: 326935, title: "斩神 第2季", marker: "", state: "blocked",
            source: "manual", usedForDates: true,
          }],
          probe: { lastRunAt: "2026-09-06T10:00:00Z" },
        });
      }
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");
    await openSubscriptionSettings();
    expect(await screen.findByText(
      "别名：TMDB 剧集组「分季（Seasons）」 · 1 个条目已作为别名映射 · 同族 1 条",
    )).toBeInTheDocument();
  });

  it("算不准就是映射失败：摆一句为什么，出口是重新映射", async () => {
    const alias = {
      publisherSeason: 1,
      sourceTmdbId: 326935,
      segments: [
        { publisherFrom: 1, publisherTo: 15, tmdbSeason: 1, tmdbEpisodeFrom: 1, episodeSpan: 15 },
        { publisherFrom: 16, publisherTo: 30, tmdbSeason: 2, tmdbEpisodeFrom: 1, episodeSpan: 15 },
      ],
      state: "pending",
      applied: false,
      source: "tmdb_group",
      summary:
        "发布组第 1 季：第 1–15 集 → TMDB 第 1 季第 1 集起；第 16–30 集 → TMDB 第 2 季第 1 集起",
      reason: "另一个方案也只差 3 天，两个都说得通",
      basis: "集号是全剧连续编号，按 TMDB 2 季的长度顺着排下来",
      matches: [{ days: 1 }, { days: 2 }],
      alternatives: [],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/map")) {
        return response({ jobId: "job-remap" });
      }
      if (String(input).includes("/season-aliases")) {
        return response({
          aliases: [alias],
          siblings: [{
            tmdbId: 326935, title: "斩神 第2季", firstAirDate: "2026-01-01",
            marker: "", state: "blocked", source: "manual", usedForDates: true,
            seasons: [{ season: 1, episodeCount: 12 }],
          }],
          probe: {},
        });
      }
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");
    await screen.findByText("S02E06");
    await openMapping();

    // 算不准是一个失败结论，不是「等你定夺」的中间态：界面上给的是为什么，
    // 出口是重新映射，没有任何一个按钮请人把它采信下来。
    await screen.findByText("没能算出映射");
    await screen.findByText("没能算出映射：另一个方案也只差 3 天，两个都说得通");
    expect(document.body.textContent).not.toContain("应用");
    // 底下拆成几段仍旧是词典自己的事，一个字都不该漏到界面上来。
    expect(document.body.textContent).not.toContain(alias.summary);
    expect(document.body.textContent).not.toContain("这一季在 TMDB 上跨了 2 季");

    fireEvent.click(screen.getByRole("button", { name: "重新映射" }));
    await screen.findByText("正在按《斩神 第2季》的编号推算别名");
    const remapped = fetchMock.mock.calls.find(([input]) => String(input).includes("/map"));
    expect(remapped?.[0]).toContain("/api/v1/subscriptions/sub-1/tmdb-siblings/326935/map");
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
  it("同族条目默认不绑，放行是人点的；同名重复条目连放行按钮都没有", async () => {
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
      if (String(input).includes("/season-aliases")) {
        return response({ aliases: [], siblings, probe: { lastRunAt: "2026-09-06T10:00:00Z" } });
      }
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");
    await screen.findByText("S02E06");
    await openMapping();

    expect(
      await screen.findByText("完美世界合集篇 · 首播 2026-03-01 · 合集篇"),
    ).toBeInTheDocument();
    // 合集篇把好几集压成一集，进得了名单也当不了日期表——两条轴各说各的。
    expect(
      screen.getByText("资源不归本订阅；集号和本订阅对不上，不参与推算"),
    ).toBeInTheDocument();
    // 同名重复条目不参与拦截，也就没什么可放行的。它哪里都不标「重复」，
    // 在人眼里和别的条目一样，只看映射了没有。
    expect(screen.getByText("完美世界 · 首播 2021-01-01")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("同名重复条目");
    // 季集结构还没探到时不写「共 0 季」——那是在陈述一个假事实。
    expect(screen.getByText("TMDB 331477")).toBeInTheDocument();
    expect(
      screen.getByText("播出日期用来推算映射"),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "放行" })).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "改回不绑" })).toBeNull();
    // 放行说的是「资源归不归本订阅」，映射说的是「拿它的编号当词典」——两回事，
    // 所以同名重复条目也有映射按钮。
    expect(screen.getAllByRole("button", { name: "映射到订阅" })).toHaveLength(2);

    fireEvent.click(screen.getByRole("button", { name: "放行" }));
    await screen.findByText("已放行，这个条目的资源可以归入本订阅");
    const allowed = fetchMock.mock.calls.find(([input]) =>
      String(input).includes("/tmdb-siblings/292312"));
    expect(allowed?.[0]).toContain("/api/v1/subscriptions/sub-1/tmdb-siblings/292312");
    expect(JSON.parse(String(allowed?.[1]?.body))).toEqual({ state: "allowed" });
  });

  it("本剧那一行探过之后要给个结论，不能空着", async () => {
    // 有同族、没映射时本剧那张卡只剩一个 TMDB 号。空着看不出是「没算出来」还是
    // 「算了没差异」——后者是结论，得说出口。没探过就还是不能说。
    const siblings = [{
      tmdbId: 292312, title: "完美世界合集篇", firstAirDate: "2026-03-01",
      marker: "合集篇", state: "blocked", source: "tmdb_search", usedForDates: false,
    }];
    const overview = (probe: unknown) => vi.fn(
      async (input: RequestInfo | URL, _init?: RequestInit) => {
        if (String(input).includes("/season-aliases")) {
          return response({ aliases: [], siblings, probe });
        }
        return response(detail);
      },
    );

    vi.stubGlobal("fetch", overview({ state: "succeeded", lastRunAt: "2026-09-06T10:00:00Z" }));
    const probed = renderPage("/subscriptions/sub-1");
    await screen.findByText("S02E06");
    await openMapping();
    expect(await screen.findByText("编号与 TMDB 一致，不需要别名")).toBeInTheDocument();
    probed.unmount();

    vi.stubGlobal("fetch", overview({ state: null, jobId: null, lastRunAt: null }));
    renderPage("/subscriptions/sub-1");
    await screen.findByText("S02E06");
    await openMapping();
    expect(
      await screen.findByText("完美世界合集篇 · 首播 2026-03-01 · 合集篇"),
    ).toBeInTheDocument();
    expect(screen.queryByText("编号与 TMDB 一致，不需要别名")).toBeNull();
  });

  it("放行过的条目不该再被说成「只用来挡资源」", async () => {
    // 挡资源和配日期表是两条独立的轴。放行掉一个没有同族标记的条目之后，它谁也
    // 不挡了，可从前那句提示只看 usedForDates，于是「已放行」底下跟着一句
    // 「只用来挡资源」，自相矛盾。融合成一行之后两条轴还是两个分句。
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
      if (String(input).includes("/season-aliases")) {
        return response({ aliases: [], siblings, probe: { lastRunAt: "2026-09-06T10:00:00Z" } });
      }
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");
    await screen.findByText("S02E06");
    await openMapping();

    expect(
      await screen.findByText("遮天大帝 · 首播 2024-01-01 · 已放行"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("资源可以归入本订阅；集号和本订阅对不上，不参与推算"),
    ).toBeInTheDocument();
    // 反过来，「年番」两件事都干，一句话得都说到。
    expect(
      screen.getByText("资源不归本订阅；播出日期用来推算映射"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "改回不绑" })).toBeInTheDocument();
  });

  it("详情页只留一行描述：有条目没能算出映射时才是警示色", async () => {
    const pending = {
      publisherSeason: 3, sourceTmdbId: null, segments: [], state: "pending",
      applied: false, source: "tmdb_group", summary: "发布组第 3 季 → TMDB 第 1 季第 107 集起",
      basis: null, reason: null, matches: [], alternatives: [],
    };
    const overview = (aliases: unknown[]) => vi.fn(
      async (input: RequestInfo | URL, _init?: RequestInit) => {
        if (String(input).includes("/season-aliases")) {
          return response({ aliases, siblings: [], probe: { lastRunAt: "2026-09-06T10:00:00Z" } });
        }
        return response(detail);
      },
    );

    vi.stubGlobal("fetch", overview([pending]));
    const { container } = renderPage("/subscriptions/sub-1");
    // 数的是条目，不是它底下拆出来的季号对照——那是词典的内部结构。
    await openSubscriptionSettings();
    expect(await screen.findByText("1 个条目待映射")).toHaveClass("status-warning");
    // 正文里不再有这两块，它们整个搬进了弹窗。
    expect(container.querySelector(".mapping-entry")).toBeNull();

    cleanup();
    // 生效之后本订阅那条别名要报一句依据，不再是「N 个条目已作为别名映射」
    // ——那句话现在专指同族条目，本订阅名下另有说法。
    vi.stubGlobal("fetch", overview([
      { ...pending, applied: true, basis: "TMDB 剧集组「分季（Seasons）」" },
    ]));
    renderPage("/subscriptions/sub-1");
    await openSubscriptionSettings();
    expect(await screen.findByText("别名：TMDB 剧集组「分季（Seasons）」")).toBeInTheDocument();
    expect(screen.queryByText("1 个条目待映射")).toBeNull();
  });

  it("有翻不动的资源编号时，详情那一行先说这件事", async () => {
    // 「还没对上」排在「没算出来」前面：前者说的是库里压着一批翻不动的资源，
    // 要人进弹窗指一个条目；后者说的是某一个条目算不出映射。
    const pending = {
      publisherSeason: 3, sourceTmdbId: null, segments: [], state: "pending",
      applied: false, source: "tmdb_group", summary: "发布组第 3 季 → TMDB 第 1 季第 107 集起",
      basis: null, reason: null, matches: [], alternatives: [],
    };
    const siblings = [{
      tmdbId: 331477, title: "一念永恒", firstAirDate: "2020-08-12",
      marker: "", state: "duplicate", source: "tmdb_search", usedForDates: true,
      seasons: [
        { season: 1, episodeCount: 52 }, { season: 2, episodeCount: 54 },
        { season: 3, episodeCount: 59 }, { season: 4, episodeCount: 35 },
        { season: 5, episodeCount: 12 },
      ],
      posterURL: "https://image.tmdb.org/t/p/w200/one.jpg",
    }];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/map")) return response({ id: "job-9" }, 202);
      if (String(input).includes("/season-aliases")) {
        return response({
          aliases: [pending], siblings, pendingSeasons: [2, 3],
          probe: { lastRunAt: "2026-09-06T10:00:00Z" },
        });
      }
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");
    // 季号是资源方写的那一套编号；有几个翻不动是词典内部的账，不摆到这一行上。
    await openSubscriptionSettings();
    expect(await screen.findByText("资源编号待匹配")).toHaveClass("status-warning");
    expect(screen.queryByText("1 个条目算出了映射，等应用")).toBeNull();

    await openMapping();
    // 五季只列前四段，再多一行摆不下。
    expect(
      await screen.findByText("TMDB 331477 · 共五季 · S01E52/S02E54/S03E59/S04E35/…"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "映射到订阅" }));
    await screen.findByText("正在按《一念永恒》的编号推算别名");
    const mapped = fetchMock.mock.calls.find(([input]) => String(input).includes("/map"));
    expect(mapped?.[0]).toContain("/api/v1/subscriptions/sub-1/tmdb-siblings/331477/map");
  });

  it("「没探过」和「探过没差异」不能长成一个样", async () => {
    const overview = (probe: unknown) => vi.fn(
      async (input: RequestInfo | URL, _init?: RequestInit) => {
        if (String(input).includes("/season-aliases")) {
          return response({ aliases: [], siblings: [], probe });
        }
        return response(detail);
      },
    );

    vi.stubGlobal("fetch", overview({ state: null, jobId: null, lastRunAt: null }));
    renderPage("/subscriptions/sub-1");
    await openSubscriptionSettings();
    expect(await screen.findByText("尚未探测")).toBeInTheDocument();
    await openMapping();
    expect(await screen.findByText("还没探测过这部剧的编号")).toBeInTheDocument();

    cleanup();
    vi.stubGlobal("fetch", overview({ state: "succeeded", jobId: "job-1", lastRunAt: "2026-09-06T10:00:00Z" }));
    renderPage("/subscriptions/sub-1");
    await openSubscriptionSettings();
    expect(await screen.findByText("未发现编号差异")).toBeInTheDocument();
    await openMapping();
    expect(
      await screen.findByText("编号和 TMDB 一致，也没有同族条目"),
    ).toBeInTheDocument();
  });

  it("重新探测是这个功能唯一的启动方式，界面上点得到", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes("/season-aliases/probe")) {
        return response({ jobId: "job-9", state: "queued", deduplicated: false });
      }
      if (String(input).includes("/season-aliases")) {
        return response({ aliases: [], siblings: [], probe: { state: null, jobId: null, lastRunAt: null } });
      }
      if (init?.method) return response({ ok: true });
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");
    await screen.findByText("S02E06");
    await openMapping();

    fireEvent.click(await screen.findByRole("button", { name: "重新探测" }));
    await screen.findByText("探测已开始");
    const probe = fetchMock.mock.calls.find(([input]) =>
      String(input).includes("/season-aliases/probe"));
    expect(probe?.[0]).toContain("/api/v1/subscriptions/sub-1/season-aliases/probe");
    expect(probe?.[1]?.method).toBe("POST");
  });

  it("电影没有季号，这一整块都不出现", async () => {
    const movie = { ...detail, kind: "movie", episodes: [] };
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => response(movie));
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("质量偏好")).toBeInTheDocument();
    expect(screen.queryByText("剧集映射")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "更多操作" }));
    expect(await screen.findByRole("menuitem", { name: "归档" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "剧集映射" })).toBeNull();
  });
});

it("排期、处理状态和库存分别显示，未知排期不显示为等待资源", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => response({
    ...detail,
    episodes: [
      { season: 1, episode: 100, status: "not_aired", airDate: "2099-01-01", airState: "scheduled", airEvidence: "tmdb_schedule", inventoryState: "missing", pipelineState: "waiting_resource", aliases: [], canResearch: false, canRetry: false, canSelectCandidate: false },
      { season: 1, episode: 101, status: "air_date_unknown", airDate: null, airState: "unknown", inventoryState: "missing", pipelineState: "waiting_resource", aliases: [], canResearch: false, canRetry: false, canSelectCandidate: false },
    ],
  })));
  try {
    renderPage("/subscriptions/sub-1?ep=all");
    expect(await screen.findByText("S01E100")).toBeInTheDocument();
    expect(screen.getByText("待播出")).toBeInTheDocument();
    expect(screen.getByText("排期待确认")).toBeInTheDocument();
    expect(screen.getByText("计划播出：2099-01-01")).toBeInTheDocument();
    expect(screen.queryByText("S02E100")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重新匹配" })).not.toBeInTheDocument();
  } finally {
    cleanup();
    vi.unstubAllGlobals();
  }
});

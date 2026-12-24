import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SubscriptionDetailPage } from "../features/subscriptions/pages/SubscriptionDetailPage";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    headers: { "Content-Type": "application/json" },
  });
}

const episodes = [
  { season: 1, episode: 1, status: "completed", inventoryState: "present", airState: "due", taskId: "task-1" },
  { season: 1, episode: 2, status: "completed", inventoryState: "present", airState: "due", taskId: "task-2" },
  { season: 1, episode: 3, status: "transferring", inventoryState: "missing", airState: "due", taskId: "task-3" },
  { season: 1, episode: 4, status: "not_aired", inventoryState: "missing", airState: "scheduled" },
  { season: 2, episode: 1, status: "awaiting_selection", inventoryState: "missing", airState: "due", taskId: "task-21", canSelectCandidate: true },
  { season: 2, episode: 2, status: "not_in_library", inventoryState: "missing", airState: "due" },
];

const detail = { id: "sub-1", title: "将夜", enabled: true, episodes };

function Search() {
  return <output>{useLocation().search}</output>;
}

function renderPage(entry: string, data: unknown = detail) {
  vi.stubGlobal("fetch", vi.fn(async () => response(data)));
  Object.defineProperty(Element.prototype, "scrollIntoView", {
    value: vi.fn(), configurable: true, writable: true,
  });
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/subscriptions/:subscriptionId" element={<SubscriptionDetailPage />} />
        </Routes>
        <Search />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const shown = () => Array.from(
  document.querySelectorAll("[data-episode]"),
  (node) => node.getAttribute("data-episode"),
);
const filter = (label: string) => fireEvent.click(
  within(screen.getByRole("group", { name: "分集筛选" })).getByRole("button", { name: label }),
);

describe("分集网格", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("首屏以实际库存汇总已入库和缺集，不把转存中移出缺集", async () => {
    renderPage("/subscriptions/sub-1");
    const overview = await screen.findByRole("region", { name: "订阅概况" });
    expect(within(overview).getByText("整剧 · 从第 1 集开始")).toBeInTheDocument();
    expect(within(overview).getByText("2 集")).toBeInTheDocument();
    expect(within(overview).getByText("3 集")).toBeInTheDocument();
    expect(within(overview).getByText("5 集")).toBeInTheDocument();
  });

  it("扫描时显示注明时间的上次库存汇总，而非当前交付证明", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail, inventoryState: "previous", presentCount: 1, missingCount: 5, expectedCount: 6,
      inventoryBlock: { reason: "scan_in_progress", lastCompleteAt: "2026-12-24T07:00:00Z" },
      episodes: episodes.map(row => ({ ...row, inventoryState: "unknown" })),
    });
    expect(await screen.findByText(/正在扫描，数量取自上次核对/)).toBeInTheDocument();
    const overview = within(screen.getByRole("region", { name: "订阅概况" }));
    for (const label of ["1 集", "5 集", "6 集"]) expect(overview.getByText(label)).toBeInTheDocument();
    expect(screen.queryByText("入库回执")).not.toBeInTheDocument();
  });

  it("核对编号时仍可筛选上次已知分集，不冒充当前入库", async () => {
    renderPage("/subscriptions/sub-1?ep=library", {
      ...detail, inventoryState: "previous", presentCount: 1, missingCount: 1, expectedCount: 2,
      inventoryBlock: {reason: "identity_backfill_pending"},
      episodes: [1, 2].map(n => ({season: 1, episode: n, status: "not_in_library", airState: "due",
        inventoryState: "unknown", previousInventoryState: n === 1 ? "present" : "missing"})),
    });
    expect(await screen.findByText(/正在核对剧集编号，数量取自上次核对/)).toBeInTheDocument();
    expect(shown()).toEqual(["1x1"]);
    filter("上次缺集");
    expect(shown()).toEqual(["1x2"]);
    expect(screen.queryByText("入库回执")).not.toBeInTheDocument();
  });

  it("库存未知时显示具体原因、对应目录和等待中的核对作业", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail, inventoryState: "unavailable", missingCount: null, presentCount: null,
      inventoryBlock: { reason: "scan_stale", rootId: "tracked-root", reconcileJobId: "job:waiting" },
    });
    const notice = within(await screen.findByRole("region", { name: "库存核对" }));
    expect(notice.getByText("库存扫描已过期，请重新扫描")).toBeInTheDocument();
    expect(notice.getByRole("link", { name: "查看扫描与媒体目录" })).toHaveAttribute("href", "/library/assets?root=tracked-root");
    expect(notice.getByRole("link", { name: "查看等待库存的核对作业" })).toHaveAttribute("href", "/jobs/job%3Awaiting");
    expect(screen.getByRole("button", { name: "缺集核对" })).toBeDisabled();
    expect(within(screen.getByRole("region", { name: "订阅概况" })).queryByText("缺少")).toBeNull();
  });

  it("新一季的订阅概况不计入其他季或播出日期未知的分集", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail, season: 3, startEpisode: 2, status: "queued",
      episodes: [
        { season: 2, episode: 5, status: "completed", aired: true },
        { season: 3, episode: 1, status: "not_in_library", aired: true },
        { season: 3, episode: 2, status: "air_date_unknown", aired: false },
      ],
    });
    const overview = await screen.findByRole("region", { name: "订阅概况" });
    expect(within(overview).getByText("追更中")).toBeInTheDocument();
    expect(within(overview).getAllByText("0 集")).toHaveLength(3);
  });

  it("未上映电影的概况显示状态与上映日期", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail, kind: "movie", status: "not_in_library", releaseDate: "2099-12-15", episodes: [],
    });
    const overview = within(await screen.findByRole("region", { name: "订阅概况" }));
    expect(overview.getByText("2099年12月15日")).toBeInTheDocument();
    expect(overview.getByText("未上映")).toBeInTheDocument();
    expect(overview.queryByText("待入库")).toBeNull();
  });

  // 排查「E275 到 E284 为什么失败」应该是一次点击，不是从头滚十五屏。
  it("有需要处理的就默认落在那一档，其余的集不铺出来", async () => {
    renderPage("/subscriptions/sub-1");
    expect(await screen.findByText("S02E01")).toBeInTheDocument();
    expect(shown()).toEqual(["2x1"]);
  });

  it("没有需要处理的分集时默认摊开全部", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail,
      episodes: [{ season: 1, episode: 1, status: "completed", taskId: "task-1" }],
    });
    expect(await screen.findByText("S01E01")).toBeInTheDocument();
    expect(shown()).toEqual(["1x1"]);
  });

  // 任务链接指名要看某一集，不能被默认筛选挡在外面。
  it("带着分集参数进来时不预筛，指名的那一集一定在", async () => {
    renderPage("/subscriptions/sub-1?episode=1x1");
    expect(await screen.findByText("S01E01")).toBeInTheDocument();
    expect(shown()).toEqual(["1x1", "1x2", "1x3", "1x4", "2x1", "2x2"]);
  });

  it("筛选库存独立于处理状态，缺集和待播分别列出", async () => {
    renderPage("/subscriptions/sub-1?ep=all");
    expect(await screen.findByText("S01E01")).toBeInTheDocument();

    filter("已入库");
    expect(shown()).toEqual(["1x1", "1x2"]);
    expect(screen.getByRole("status").textContent).toContain("ep=library");

    filter("进行中");
    expect(shown()).toEqual(["1x3"]);

    filter("缺集");
    expect(shown()).toEqual(["1x3", "2x1", "2x2"]);

    filter("待播出");
    expect(shown()).toEqual(["1x4"]);

    filter("需要处理");
    expect(shown()).toEqual(["2x1"]);
  });

  it("历史任务完成不能冒充当前 STRM，没有库存证据也不算缺集", async () => {
    renderPage("/subscriptions/sub-1?ep=pending", { ...detail, episodes: [
      { season: 1, episode: 1, status: "completed", taskId: "old", airState: "due", inventoryState: "missing" },
      { season: 1, episode: 2, status: "completed", taskId: "older", airState: "due", inventoryState: "unknown" },
    ] });
    const missing = await screen.findByText("S01E01");
    expect(within(missing.closest(".episode") as HTMLElement).queryByText("已入库")).not.toBeInTheDocument();
    expect(shown()).toEqual(["1x1"]);
    filter("已入库");
    expect(shown()).toEqual([]);
    filter("全部");
    expect(await screen.findByText("库存待核对")).toBeInTheDocument();
  });

  it("多季时按季折叠，需要动手的那一季默认摊开", async () => {
    renderPage("/subscriptions/sub-1?ep=all");
    await screen.findByText("S01E01");

    const seasons = Array.from(document.querySelectorAll("details.episode-season"));
    expect(seasons.map((node) => node.querySelector("strong")?.textContent?.trim()))
      .toEqual(["第 1 季", "第 2 季"]);
    expect(seasons.map((node) => (node as HTMLDetailsElement).open)).toEqual([false, true]);
    expect(seasons[1].querySelector("summary > span")?.textContent).toBe("2 集 · 需处理 1");
  });

  it("只有一季时不套折叠层——一部剧折一次没有意义", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail,
      episodes: [{ season: 1, episode: 1, status: "completed", taskId: "task-1" }],
    });
    await screen.findByText("S01E01");
    expect(document.querySelectorAll("details.episode-season")).toHaveLength(0);
  });

  // 一张失败卡以前有正常卡片的三倍高，一屏里就再也看不见别的集了。
  it("失败说明卡面只留第一句，全文收进展开层", async () => {
    const long = "转存失败：分享链接已经失效，或者提取码不对。可以先在资源库里检测这条链接，再决定要不要换一个来源重试。";
    renderPage("/subscriptions/sub-1", {
      ...detail,
      episodes: [{
        season: 1, episode: 9, status: "failed", taskId: "task-9", canRetry: true,
        failure: { code: "transfer_failed", message: long },
      }],
    });
    await screen.findByText("S01E09");

    const box = document.querySelector("details.episode-failure")!;
    expect(box.querySelector("summary")?.textContent).toBe("转存失败：分享链接已经失效，或者提取码不对。");
    expect((box as HTMLDetailsElement).open).toBe(false);
    expect(box.textContent).toBe(long);
  });

  it("短的失败说明不套展开层", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail,
      episodes: [{
        season: 1, episode: 9, status: "failed", taskId: "task-9",
        failure: { code: "x", message: "115 返回了风控" },
      }],
    });
    await screen.findByText("S01E09");
    expect(document.querySelectorAll("details.episode-failure")).toHaveLength(0);
    expect(screen.getByText("115 返回了风控")).toBeInTheDocument();
  });
});

describe("两套编号", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("保留订阅定位并标出当前整理编号", async () => {
    renderPage("/subscriptions/sub-1?episode=2x1", {
      ...detail,
      episodes: [{
        season: 2, episode: 1, status: "completed",
        episodeOutput: { tmdbId: 229192, season: 1, episode: 54 },
      }],
    });
    expect(await screen.findByText("S02E01")).toBeInTheDocument();
    expect(screen.getByText("当前整理编号 S01E54 · TMDB 229192")).toBeInTheDocument();
    expect(document.querySelector('[data-episode="2x1"]')).toHaveClass("is-focused");
  });

  // 《一念永恒》的资源全按 S03E49 命名。卡片上只有 S01E155 时，为什么某个包
  // 能对上，界面上一个字都看不出来。
  it("有对照的那一集，把资源里的写法作为别名写出来", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail,
      episodes: [{
        season: 1, episode: 155, status: "not_in_library",
        aliases: [{ season: 3, episode: 49 }],
      }],
    });
    expect(await screen.findByText("S01E155")).toBeInTheDocument();
    expect(screen.getByText("别名：S03E49")).toBeInTheDocument();
  });

  // 《沧元图》两条对照都是「季标签只是装饰」，每一集都落在两条里。
  it("落在好几条对照里的，一行摆得下", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail,
      episodes: [{
        season: 1, episode: 1, status: "not_in_library",
        aliases: [{ season: 2, episode: 1 }, { season: 3, episode: 1 }],
      }],
    });
    expect(await screen.findByText("S01E01")).toBeInTheDocument();
    expect(screen.getByText("别名：S02E01、S03E01")).toBeInTheDocument();
  });

  // 一念永恒 E1–E52 一条对照都没有。没有就什么都不写——「无」也是一句要读的话。
  it("没有对照的那一集，卡面上不多这一行", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail,
      episodes: [{ season: 1, episode: 1, status: "not_in_library" }],
    });
    expect(await screen.findByText("S01E01")).toBeInTheDocument();
    expect(document.querySelector(".episode-alias")).toBeNull();
  });
});

describe("订阅详情的操作", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("主操作区只留缺集核对，其余的收进更多并各带一句说明", async () => {
    renderPage("/subscriptions/sub-1", {
      ...detail,
      episodes: [{ season: 1, episode: 9, status: "waiting_resource", taskId: "task-9", canResearch: true }],
    });
    await screen.findByRole("heading", { level: 1, name: "将夜" });

    const actions = screen.getByRole("banner");
    expect(Array.from(actions.querySelectorAll(".page-actions > button"), (node) => node.textContent))
      .toEqual(["缺集核对"]);
    expect(actions.querySelector(".more-menu")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "更多操作" }));
    const items = screen.getAllByRole("menuitem");
    expect(items.map((node) => node.querySelector("span")?.firstChild?.textContent))
      .toEqual(["资源刷新", "手动补集", "剧集映射", "暂停订阅", "重跑整条订阅", "归档"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "重跑整条订阅" }));
    const dialog = screen.getByRole("dialog", { name: "重跑整条订阅" });
    const restart = "/api/v1/subscriptions/sub-1/restart";
    expect(fetch).not.toHaveBeenCalledWith(restart, expect.anything());
    fireEvent.click(within(dialog).getByRole("button", { name: "重跑" }));
    expect(fetch).toHaveBeenCalledWith(restart, expect.objectContaining({ method: "POST" }));
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { EpisodeNumberingPanel } from "../features/episodes/components/EpisodeNumberingPanel";
import type { EpisodeSourceResolution } from "../types";

const row: EpisodeSourceResolution = {
  statementId: "statement-private-id", originId: "origin-private-id", seriesId: "series-private-id", workTitle: "沧元图",
  primaryTmdbId: 229192, declaredSeason: null, declaredEpisode: 100, revision: 7, status: "resolved", reason: "resolved",
  selected: { mode: "auto", variantId: null, sourceTmdbId: null },
  targets: [{ episodeId: "episode-private-id", output: { tmdbId: 229192, season: 1, episode: 100 }, continuous: [{ season: 1, episode: 100 }], seasonal: [{ season: 1, episode: 100 }] }],
};

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), { status, headers: { "Content-Type": "application/json" } });
}
function page(value: EpisodeSourceResolution) {
  return { items: [value], pending: false, preview: false, nextCursor: null, seriesOptions: [{ seriesId: value.seriesId, truncated: false, options: [
    { label: "自动识别", mode: "auto" }, { label: "分季编号 · 官方分季", mode: "seasonal", variantId: "group:internal-hash" },
  ] }] };
}
function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><MemoryRouter><EpisodeNumberingPanel resourceId="resource" origins={{ "origin-private-id": "PanSou" }} /></MemoryRouter></QueryClientProvider>);
}

describe("逐来源编号确认", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("区分未知季与 S00，展示原生输出和两套编号，不展示内部 ID 或摘要", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response(page(row))));
    renderPanel();
    expect(await screen.findByText("原始未标季号 · E100", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("唯一匹配推断")).toBeInTheDocument();
    expect(screen.getByText("整理输出：TMDB 229192 · S01E100")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("private-id");
    expect(document.body.textContent).not.toContain("internal-hash");
  });

  it("先预览再以修订号和实际目标确认单集，不自行更新其他集", async () => {
    const original = { ...row, declaredSeason: 2, declaredEpisode: 1, status: "ambiguous" as const, reason: "multiple_episode_identities" };
    const projected = { ...original, status: "resolved" as const, reason: "resolved", selected: { mode: "seasonal" as const, variantId: "group:internal-hash" },
      targets: [{ episodeId: "episode54", output: { tmdbId: 229192, season: 1, episode: 54 }, continuous: [{ season: 1, episode: 54 }], seasonal: [{ season: 2, episode: 1 }] }] };
    let saved = false;
    const writes: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      if (init?.method === "PUT") { writes.push(JSON.parse(String(init.body))); saved = true; return response({ statementId: original.statementId, revision: 8, status: "resolved" }); }
      if (path.includes("previewMode=seasonal")) return response({ ...page(projected), preview: true });
      if (path.includes("previewMode=")) return response({ ...page(original), preview: true });
      return response(page(saved ? { ...projected, revision: 8 } : original));
    }));
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: "核对该集编号" }));
    const dialog = await screen.findByRole("dialog", { name: "核对该集编号" });
    fireEvent.change(within(dialog).getByRole("combobox"), { target: { value: JSON.stringify(["seasonal", "group:internal-hash", null]) } });
    await within(dialog).findByText("整理输出：TMDB 229192 · S01E54");
    fireEvent.click(within(dialog).getByRole("button", { name: "确认该集方案" }));
    expect(await screen.findByText("该集编号方案已确认")).toBeInTheDocument();
    expect(writes).toEqual([{ statementId: original.statementId, originId: original.originId, episodes: [1], expectedRevision: 7, mode: "seasonal", variantId: "group:internal-hash",
      expectedTargets: [{ declaredEpisode: 1, episodeId: "episode54", output: { tmdbId: 229192, season: 1, episode: 54 } }] }]);
    expect(document.body.textContent).not.toContain("internal-hash");
  });

  it("文件冲突不可通过方案选择放行，S00 显示为特别篇坐标", async () => {
    const conflict = { ...row, declaredSeason: 0, declaredEpisode: 1, status: "conflict" as const, reason: "file_observation_conflict" };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => response({ ...page(conflict), preview: String(input).includes("previewMode=") })));
    renderPanel();
    expect(await screen.findByText("文件观测冲突")).toBeInTheDocument();
    expect(screen.getByText("原始编号：S00E01", { exact: false })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "核对该集编号" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("combobox"), { target: { value: JSON.stringify(["seasonal", "group:internal-hash", null]) } });
    await within(dialog).findByText("文件观测冲突");
    expect(within(dialog).getByRole("button", { name: "确认该集方案" })).toBeDisabled();
  });
});

it("有唯一获证任务时只给同一待办入口，不重复显示场内确认按钮", async()=>{
  vi.stubGlobal("fetch",vi.fn(async()=>response(page({...row,
    pendingDecision:{id:"media:t",updatedAt:"current",proposalToken:"proof"}}))));
  try{
    renderPanel();
    const link=await screen.findByRole("link",{name:"处理编号待办"});
    expect(link.getAttribute("href")).toContain("/jobs/decisions/media%3At?at=current&proposal=proof");
    expect(screen.queryByRole("button",{name:"核对该集编号"})).toBeNull();
  }finally{cleanup();vi.unstubAllGlobals();}
});

it("合并相同歧义证据但保留独立来源，其他目标不混入", async () => {
  const rows = [row, {...row, statementId:"stmt2",originId:"origin2"}, {...row, statementId:"stmt3",declaredSeason:0}];
  vi.stubGlobal("fetch",vi.fn(async()=>response({...page(row),items:rows})));
  try {
    renderPanel();
    const summary = await screen.findByText("2 份来源声明");
    expect(document.querySelectorAll(".episode-numbering-row")).toHaveLength(2);
    fireEvent.click(summary);
    fireEvent.click(within(summary.parentElement!).getAllByRole("button",{name:"核对该集编号"})[1]);
    await screen.findByRole("dialog");
    await vi.waitFor(()=>expect(vi.mocked(fetch).mock.calls.some(([url])=>String(url).includes("statementId=stmt2"))).toBe(true));
  } finally { cleanup(); vi.unstubAllGlobals(); }
});

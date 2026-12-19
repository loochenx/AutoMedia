import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { EpisodeIdentityPanel } from "../features/episodes/components/EpisodeIdentityPanel";
import type { EpisodeWorkView, NativeEpisodeItem, NativeEpisodePage } from "../types";

function response(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}
function work(tmdbId: number): EpisodeWorkView {
  return { seriesId: `private-series-${tmdbId}`, requestedTmdbId: tmdbId, primaryTmdbId: tmdbId, revision: 7,
    executionState: "preparing", executionSupported: true, commandsEnabled: true,
    members: [{ tmdbId, title: "沧元图", primary: true, metadataComplete: true, metadataFresh: true,
      metadataFetchedAt: "2026-10-31T00:00:00Z", nativeEpisodeCount: 100, mappedEpisodeCount: 100 }], associations: [] };
}
function native(tmdbId: number, season: number, episode: number): NativeEpisodeItem {
  return { native: { tmdbId, season, episode }, title: "原生集名", airDate: "2026-09-01", mappingState: "mapped", reason: "resolved",
    target: { episodeId: "private-episode-id", output: { tmdbId, season, episode }, continuous: [], seasonal: [] } };
}
function page(item: NativeEpisodeItem): NativeEpisodePage {
  return { tmdbId: item.native.tmdbId, primaryTmdbId: item.native.tmdbId, workRevision: 7, metadataRevision: 2,
    metadataFresh: true, metadataComplete: true, items: [item] };
}
function renderPanel(value = work(229192)) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const element = (view: EpisodeWorkView) => <QueryClientProvider client={queryClient}><MemoryRouter><EpisodeIdentityPanel work={view} /></MemoryRouter></QueryClientProvider>;
  const result = render(element(value));
  return { ...result, update: (view: EpisodeWorkView) => result.rerender(element(view)) };
}
async function readOther() {
  fireEvent.change(screen.getByLabelText("另一条目的 TMDB ID"), { target: { value: "987654" } });
  fireEvent.click(screen.getByRole("button", { name: "读取另一条目" }));
  await screen.findByRole("region", { name: "来源原生编号" });
}
function setup(onWrite: (body: unknown, path: string) => Response = () => response({ id: "association", revision: 1, state: "active" })) {
  const writes: Array<{ body: unknown; path: string }> = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body)); writes.push({ body, path }); return onWrite(body, path);
    }
    if (path.includes("/987654/episodes")) return response(page(native(987654, 2, 1)));
    if (path.includes("/229192/episodes")) return response(page(native(229192, 1, 54)));
    return response(work(987654));
  }));
  return writes;
}
async function selectPair() {
  const source = await screen.findByRole("region", { name: "来源原生编号" });
  const target = screen.getByRole("region", { name: "主 TMDB 原生编号" });
  fireEvent.click(await within(source).findByRole("button", { name: "S02E01 · 原生集名" }));
  fireEvent.click(await within(target).findByRole("button", { name: "S01E54 · 原生集名" }));
  fireEvent.click(screen.getByRole("button", { name: "加入该集对应" }));
}

describe("作品身份与逐集确认", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("显示明确主 TMDB，兼容状态不允许修改且不显示内部身份", () => {
    setup(); renderPanel({ ...work(229192), commandsEnabled: false });
    expect(screen.getByText("整理使用主 TMDB 229192 的原生编号")).toBeInTheDocument();
    expect(screen.getByText("当前为兼容或准备状态，可查看已同步资料，尚未开放关联修改。")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "同步本条目资料" })).toBeDisabled();
    expect(document.body.textContent).not.toContain("private-series");
  });

  it("HTTP 逐集选择后仍需确认主条目，以已查看的修订号提交有限配对", async () => {
    const browserCrypto = globalThis.crypto;
    vi.stubGlobal("crypto", { getRandomValues: (bytes: Uint8Array) => browserCrypto.getRandomValues(bytes) });
    const writes = setup(() => response({ id: "association", revision: 1, state: "active", rematch: 2, held: 1, unchanged: 3 }));
    renderPanel(); await readOther(); await selectPair();
    expect(screen.getByRole("button", { name: "保存作品关联" })).toBeDisabled();
    expect(writes).toHaveLength(0);
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "保存作品关联" }));
    await screen.findByText("作品关联已保存。待重新匹配 2 项，暂停核对 1 项，未受影响 3 项。");
    expect(writes).toHaveLength(1);
    expect(writes[0].path.split("/").at(-1)).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect(writes[0].body).toEqual({ primaryTmdbId: 229192, secondaryTmdbId: 987654, confirmedPrimaryTmdbId: 229192,
      expectedPrimaryRevision: 7, expectedSecondaryRevision: 7,
      pairs: [{ source: { tmdbId: 987654, season: 2, episode: 1 }, target: { tmdbId: 229192, season: 1, episode: 54 } }] });
    expect(document.body.textContent).not.toContain("private-episode-id");
  });

  it("所选对应的资料变化后不能拿新修订号提交旧选择", async () => {
    const writes = setup(); const view = renderPanel(); await readOther(); await selectPair();
    fireEvent.click(screen.getByRole("checkbox"));
    view.update({ ...work(229192), revision: 8 });
    expect(await screen.findByText("已选对应依赖的资料已变化，请移除后重新核对各集。")).toBeInTheDocument();
    expect(screen.getByRole("checkbox")).toBeDisabled();
    expect(screen.getByRole("button", { name: "保存作品关联" })).toBeDisabled();
    expect(writes).toHaveLength(0);
  });

  it("冲突保留选择，人工重试复用相同幂等请求而不自动重发", async () => {
    const writes = setup(() => response({ detail: "资料已变化" }, 409)); renderPanel(); await readOther(); await selectPair();
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "保存作品关联" }));
    await screen.findByText("资料已变化");
    expect(writes).toHaveLength(1);
    expect(screen.getByRole("list", { name: "待确认逐集对应" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "保存作品关联" }));
    await screen.findByText("资料已变化");
    expect(writes).toHaveLength(2);
    expect(writes[0]).toEqual(writes[1]);
  });
});

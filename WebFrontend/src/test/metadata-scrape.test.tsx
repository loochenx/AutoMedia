import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ConfigurationPage } from "../pages/ConfigurationPage";
import { MediaDetailPage } from "../pages/MediaDetailPage";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function stubFetch(routes: Record<string, unknown>) {
  const calls: Array<{ path: string; method: string }> = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    calls.push({ path, method: (init?.method || "GET").toUpperCase() });
    for (const [prefix, payload] of Object.entries(routes)) {
      if (path === prefix || path.startsWith(`${prefix}?`)) return response(payload);
    }
    return response({});
  }));
  return calls;
}

function wrap(children: React.ReactNode, entry: string, path?: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        {path ? <Routes><Route path={path} element={children} /></Routes> : children}
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("刮削入口", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("运行设置里能整库重建元数据", async () => {
    const calls = stubFetch({ "/api/v1/settings": {}, "/api/v1/drives": [] });
    wrap(<ConfigurationPage />, "/config?section=runtime&tab=paths");

    const button = await screen.findByRole("button", { name: "重建元数据" });
    fireEvent.click(button);
    await waitFor(() => expect(calls).toContainEqual({
      path: "/api/v1/system/metadata/rebuild", method: "POST",
    }));
    expect(await screen.findByText("已开始重建媒体元数据")).toBeInTheDocument();
  });

  it("媒体详情页能重刮单条，匹配不到 TMDB 时不给入口", async () => {
    const calls = stubFetch({
      "/api/v1/library/m1": {
        title: "剑来", kind: "tv", tmdbId: 259537, episodes: [],
      },
    });
    wrap(<MediaDetailPage />, "/library/m1", "/library/:mediaId");

    fireEvent.click(await screen.findByRole("button", { name: "重新刮削" }));
    await waitFor(() => expect(calls).toContainEqual({
      path: "/api/v1/library/m1/scrape", method: "POST",
    }));
    cleanup();

    stubFetch({ "/api/v1/library/m2": { title: "没匹配上", kind: "tv", episodes: [] } });
    wrap(<MediaDetailPage />, "/library/m2", "/library/:mediaId");
    expect(await screen.findByText("没匹配上")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重新刮削" })).toBeNull();
  });
});

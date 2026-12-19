import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AddSubscriptionPage } from "../features/subscriptions/pages/AddSubscriptionPage";
import { TmdbDetailPage } from "../features/subscriptions/pages/TmdbDetailPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function CurrentLocation() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname}{location.search}</output>;
}

function renderFlow(fetcher: typeof fetch, initialEntry = "/subscriptions/add") {
  vi.stubGlobal("fetch", vi.fn(fetcher));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/subscriptions/add" element={<AddSubscriptionPage />} />
          <Route path="/subscriptions/tmdb/:mediaType/:tmdbId" element={<TmdbDetailPage />} />
          <Route path="/subscriptions/:subscriptionId" element={<p>订阅详情</p>} />
        </Routes>
        <CurrentLocation />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const searchResults = [{
  id: 271016,
  mediaType: "tv",
  title: "九门",
  year: 2026,
  subscribed: false,
  inLibrary: false,
}];

const detail = {
  id: 271016,
  mediaType: "tv",
  title: "九门",
  overview: "民国悬疑剧",
  posterPath: "/nine.jpg",
  firstAirDate: "2026-01-01",
  genres: ["剧情", "悬疑"],
  seasons: [
    { season: 1, episodeCount: 12, name: "第一季" },
    { season: 2, episodeCount: 8, name: "第二季" },
  ],
  subscribed: false,
  inLibrary: false,
};

describe("添加订阅流程", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("空关键词不请求，输入停止约 300ms 后才搜索", async () => {
    const calls: string[] = [];
    renderFlow(async (input) => {
      calls.push(String(input));
      return response(searchResults);
    });

    expect(screen.getByRole("searchbox", {name:"搜索片名"})).toHaveValue("");
    await act(() => new Promise((resolve) => window.setTimeout(resolve, 350)));
    expect(calls).toHaveLength(0);

    fireEvent.change(screen.getByPlaceholderText("搜索片名"), { target: { value: "九门" } });
    expect(calls).toHaveLength(0);
    expect(await screen.findByText("九门")).toBeInTheDocument();
    expect(calls).toEqual([
      "/api/v1/discovery/search?query=%E4%B9%9D%E9%97%A8&mediaType=tv",
    ]);
  });

  it("搜索、选择、确认季与起始集后只创建一次，并进入订阅详情", async () => {
    const posts: unknown[] = [];
    let finishPost: ((value: Response) => void) | undefined;
    renderFlow(async (input, init) => {
      const url = String(input);
      if (init?.method === "POST") {
        posts.push(JSON.parse(String(init.body)));
        return await new Promise<Response>((resolve) => { finishPost = resolve; });
      }
      if (url.startsWith("/api/v1/discovery/search")) return response(searchResults);
      if (url === "/api/v1/discovery/tv/271016") return response(detail);
      return response({});
    });

    fireEvent.change(screen.getByPlaceholderText("搜索片名"), { target: { value: "九门" } });
    fireEvent.click(await screen.findByText("九门"));

    expect(await screen.findByRole("heading", { name: "九门" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "返回搜索结果" }))
      .toHaveAttribute("href", "/subscriptions/add?q=%E4%B9%9D%E9%97%A8&kind=tv");
    expect(screen.getByLabelText("订阅季")).toHaveValue("1");

    fireEvent.change(screen.getByLabelText("订阅季"), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText("追更范围"), { target: { value: "custom" } });
    fireEvent.change(screen.getByLabelText("起始集数"), { target: { value: "3" } });
    const create = screen.getByRole("button", { name: "订阅本季" });
    fireEvent.click(create);
    fireEvent.click(create);

    expect(posts).toHaveLength(1);
    expect(posts[0]).toMatchObject({
      title: "九门",
      tmdbId: 271016,
      kind: "tv",
      season: 2,
      startEpisode: 3,
    });

    await act(async () => { finishPost?.(response({ id: "sub-9", jobId: "job-1" })); });
    expect(await screen.findByText("订阅详情")).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/subscriptions/sub-9");
  });

  it("已订第 1 季仍可添加第 2 季，并能打开已有订阅", async () => {
    renderFlow(async (input) => {
      if (String(input).startsWith("/api/v1/discovery/search")) {
        return response([{ ...searchResults[0], subscribed: true, subscriptionId: "sub-1" }]);
      }
      return response({
        ...detail, subscribed: true, subscriptionId: "sub-1",
        seasons: [{ ...detail.seasons[0], subscriptionId: "sub-1" }, detail.seasons[1]],
      });
    });
    fireEvent.change(screen.getByPlaceholderText("搜索片名"), { target: { value: "九门" } });
    fireEvent.click(await screen.findByText("九门"));

    expect(await screen.findByRole("button", { name: "订阅本季" })).toBeEnabled();
    expect(screen.getByLabelText("订阅季")).toHaveValue("2");
    fireEvent.change(screen.getByLabelText("订阅季"), { target: { value: "1" } });
    fireEvent.click(screen.getByRole("button", { name: "查看订阅" }));
    expect(await screen.findByText("订阅详情")).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/subscriptions/sub-1");
  });

  it("创建失败后保留用户选择，允许直接重试", async () => {
    renderFlow(async (input, init) => {
      const url = String(input);
      if (init?.method === "POST") return response({ detail: "创建失败" }, 500);
      if (url.startsWith("/api/v1/discovery/search")) return response(searchResults);
      if (url === "/api/v1/discovery/tv/271016") return response(detail);
      return response({});
    }, "/subscriptions/tmdb/tv/271016?q=%E4%B9%9D%E9%97%A8&kind=tv&discover=1");

    await screen.findByRole("heading", { name: "九门" });
    fireEvent.change(screen.getByLabelText("订阅季"), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText("追更范围"), { target: { value: "custom" } });
    fireEvent.change(screen.getByLabelText("起始集数"), { target: { value: "4" } });
    fireEvent.click(screen.getByRole("button", { name: "订阅本季" }));

    expect(await screen.findByText("创建失败")).toBeInTheDocument();
    expect(screen.getByLabelText("订阅季")).toHaveValue("2");
    expect(screen.getByLabelText("起始集数")).toHaveValue(4);
    await waitFor(() => expect(screen.getByRole("button", { name: "订阅本季" })).toBeEnabled());
  });
  it("并发归档后只读重核原季，不切换到下一季或暗中恢复", async () => {
    let archived = false;
    const writes: string[] = [];
    renderFlow(async (input, init) => {
      const url = String(input);
      if (init?.method === "POST") {
        writes.push(url);
        archived = true;
        return response({detail:"该范围已有归档订阅，请查看原记录后恢复"}, 409);
      }
      if (url === "/api/v1/discovery/tv/271016") return response({
        ...detail, seasons: [{...detail.seasons[0], archivedSubscriptionId: archived ? "old-S1" : null}, detail.seasons[1]],
      });
      return response({});
    }, "/subscriptions/tmdb/tv/271016");
    fireEvent.click(await screen.findByRole("button", {name:"订阅本季"}));
    await screen.findByRole("button", {name:"查看归档订阅"});
    expect(screen.getByLabelText("订阅季")).toHaveValue("1");
    expect(writes).toEqual(["/api/v1/subscriptions/create-only"]);
  });

  it("没有可信季信息时不凭空创建第一季", async () => {
    const writes: string[] = [];
    renderFlow(async (input, init) => {
      if (init?.method === "POST") writes.push(String(input));
      return response({...detail,seasons:[],subscribed:false});
    }, "/subscriptions/tmdb/tv/271016");
    expect(await screen.findByRole("button", {name:"订阅本季"})).toBeDisabled();
    expect(screen.getByText(/尚未确认可订阅的季/)).toBeVisible();
    expect(writes).toEqual([]);
  });

});

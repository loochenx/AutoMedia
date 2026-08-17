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

  it("在已定位的分集上点人工选源不再重复滚动", async () => {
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
    fireEvent.click(screen.getByRole("button", { name: "人工选源" }));
    expect(await screen.findByRole("heading", { name: "候选资源" })).toBeInTheDocument();
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });
});

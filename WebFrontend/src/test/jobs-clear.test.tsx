import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JobsPage } from "../pages/JobsPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("任务中心清理", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("直接清理已完成作业并刷新列表", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      if (path === "/api/v1/jobs/summary") {
        return response({
          clearableCount: 1,
          modules: { media: {}, resources: {}, sync: {}, system: {} },
        });
      }
      if (path.startsWith("/api/v1/jobs?")) {
        return response({ items: [], nextCursor: null });
      }
      if (path === "/api/v1/jobs/clear-completed" && init?.method === "POST") {
        return response({ deletedJobs: 1, hiddenMediaTasks: 0, clearedAt: "now" });
      }
      if (path === "/api/v1/dashboard") return response({});
      return response({});
    });
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("localStorage", { getItem: vi.fn(() => null) });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/jobs"]}>
          <JobsPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "更多操作" }));
    const button = await screen.findByRole("menuitem", { name: "清空已完成" });
    fireEvent.click(button);
    expect(await screen.findByText("已清理 1 个任务，媒体历史保留")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/jobs/clear-completed",
      expect.objectContaining({ method: "POST" }),
    );
  });
});

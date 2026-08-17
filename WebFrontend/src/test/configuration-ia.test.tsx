import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ConfigurationPage } from "../pages/ConfigurationPage";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

describe("配置中心信息架构", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("合并服务连接与运行设置，并保留内部页签", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if (path === "/api/v1/settings") return response({});
      if (path === "/api/v1/drives") return response([]);
      if (path === "/api/v1/drives/115/risk-status") return response([]);
      return response({});
    }));
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/config?section=runtime&tab=paths"]}>
          <ConfigurationPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getByRole("heading", { name: "配置中心" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "运行设置" })).toHaveClass("active");
    expect(await screen.findByRole("button", { name: "基础路径" })).toHaveClass("active");
    fireEvent.click(screen.getByRole("button", { name: "服务连接" }));
    expect(await screen.findByText("暂无网盘")).toBeInTheDocument();
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { IntegrationsPage } from "../pages/IntegrationsPage";

function jsonResponse(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Telegram 登录交互", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("连接失败时展示即时反馈和服务端错误", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      if (path === "/api/v1/telegram/auth/qr" && init?.method === "POST") {
        await new Promise((resolve) => setTimeout(resolve, 10));
        return jsonResponse(
          { detail: "无法连接 Telegram，请检查系统设置中的代理地址" },
          502,
        );
      }
      if (path === "/api/v1/telegram/account") {
        return jsonResponse({ configured: true, status: "logged_out" });
      }
      if (path === "/api/v1/telegram/channels") {
        return jsonResponse([]);
      }
      return jsonResponse({ detail: "not found" }, 404);
    });
    vi.stubGlobal("fetch", fetchMock);
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/integrations?tab=telegram"]}>
          <IntegrationsPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const button = await screen.findByRole("button", {
      name: "生成登录二维码",
    });
    fireEvent.click(button);
    expect(
      screen.getByRole("button", { name: "正在连接 Telegram…" }),
    ).toBeDisabled();
    expect(
      await screen.findByText("无法连接 Telegram，请检查系统设置中的代理地址"),
    ).toBeInTheDocument();
    await waitFor(() => expect(button).not.toBeDisabled());
  });

  it("兼容后端 completed 登录状态", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input) === "/api/v1/telegram/account") {
          return jsonResponse({
            configured: true,
            status: "completed",
            displayName: "Media Vault",
          });
        }
        return jsonResponse([]);
      }),
    );
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/integrations?tab=telegram"]}>
          <IntegrationsPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("已登录")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "注销资源账号" }),
    ).toBeInTheDocument();
  });
});

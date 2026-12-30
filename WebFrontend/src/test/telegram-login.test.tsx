import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TelegramAccount, TelegramChannels } from "../features/system/config/TelegramPanel";

function jsonResponse(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Telegram 登录交互", () => {
  afterEach(() => {
    cleanup();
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
        <MemoryRouter initialEntries={["/config?tab=telegram"]}>
          <TelegramAccount />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const button = await screen.findByRole("button", {
      name: "生成二维码",
    });
    fireEvent.click(button);
    expect(
      screen.getByRole("button", { name: "连接中…" }),
    ).toBeDisabled();
    expect(
      await screen.findByText("无法连接 Telegram，请检查系统设置中的代理地址"),
    ).toBeInTheDocument();
    await waitFor(() => expect(button).not.toBeDisabled());
  });

  it("轮换到新二维码，不继续展示过期的旧图或加载错误", async () => {
    const expires = "2026-12-29T12:00:00Z";
    const state = { configured: true, status: "pending", qrExpiresAt: expires };
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse(state)));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={queryClient}><MemoryRouter><TelegramAccount /></MemoryRouter></QueryClientProvider>);
    const initial = await screen.findByRole("img", { name: "Telegram 登录二维码" });
    const previous = initial.getAttribute("src");
    fireEvent.error(initial);
    expect(await screen.findByText("二维码加载失败，请重新生成")).toBeVisible();
    state.qrExpiresAt = "2026-12-29T12:00:30Z";
    await queryClient.invalidateQueries({ queryKey: ["telegram-account"] });
    await waitFor(() => expect(screen.getByRole("img", { name: "Telegram 登录二维码" })).not.toHaveAttribute("src", previous));
    expect(screen.queryByText("二维码加载失败，请重新生成")).not.toBeInTheDocument();
  });

  it("已配置但未登录时可修正凭据，无需先注销或发起登录", async () => {
    const calls = vi.fn(async (_input: RequestInfo | URL) => jsonResponse({ configured: true, status: "logged_out" }));
    vi.stubGlobal("fetch", calls);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={queryClient}><MemoryRouter><TelegramAccount /></MemoryRouter></QueryClientProvider>);
    fireEvent.click(await screen.findByRole("button", { name: "修改 API 凭据" }));
    expect(screen.getByLabelText("Telegram API Hash")).toHaveValue("");
    expect(screen.getByRole("button", { name: "生成二维码" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "收起 API 凭据" }));
    expect(screen.getByRole("button", { name: "生成二维码" })).toBeEnabled();
    expect(calls.mock.calls.every(args => String(args[0]) === "/api/v1/telegram/account")).toBe(true);
  });

  it("会话清除失败时保留注销重试入口，不显示已登录或生成二维码", async () => {
    let state = "authorized";
    let count = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/auth/logout")) {
        count++;
        state = count === 1 ? "logout_failed" : "logged_out";
        return jsonResponse(count === 1 ? { detail: "本地会话未能清理，请重试注销" } : { status: "ok" }, count === 1 ? 503 : 200);
      }
      return jsonResponse({ configured: true, status: state });
    }));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={queryClient}><MemoryRouter><TelegramAccount /></MemoryRouter></QueryClientProvider>);
    fireEvent.click(await screen.findByRole("button", { name: "注销" }));
    fireEvent.click(screen.getByRole("button", { name: "确认注销" }));
    await screen.findByText("注销未完成");
    expect(screen.queryByRole("button", { name: "生成二维码" })).not.toBeInTheDocument();
    expect(screen.queryByText("已登录")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重试注销" }));
    fireEvent.click(screen.getByRole("button", { name: "确认注销" }));
    expect(await screen.findByRole("button", { name: "生成二维码" })).toBeEnabled();
    expect(count).toBe(2);
  });

  it.each([
    ["failed", "频道同步失败"],
    ["succeeded", "频道同步完成"],
  ])("按单频道同步回执显示结果 %s", async (state, expected) => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      switch (String(input)) {
        case "/api/v1/telegram/account": return jsonResponse({ status: "authorized" });
        case "/api/v1/telegram/channels": return jsonResponse([{ id: "a", title: "追剧", enabled: true }]);
        case "/api/v1/telegram/sync": return jsonResponse({ state }, 202);
        default: return jsonResponse({ state: "idle" });
      }
    }));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter><TelegramChannels /></MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "更多操作：追剧" }));
    fireEvent.click(await screen.findByText("同步此频道"));
    expect(await screen.findByText(expected)).toBeVisible();
    expect(screen.queryByText("同步已开始")).not.toBeInTheDocument();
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
        <MemoryRouter initialEntries={["/config?tab=telegram"]}>
          <TelegramAccount />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("已登录")).toBeInTheDocument();
    const logout = screen.getByRole("button", { name: "注销" });
    const requests = () => vi.mocked(fetch).mock.calls.filter(([url, init]) =>
      String(url).endsWith("/telegram/auth/logout") && init?.method === "POST");
    fireEvent.click(logout);
    expect(screen.getByText(/停止同步资源频道/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(requests()).toHaveLength(0);
    fireEvent.click(logout);
    fireEvent.click(screen.getByRole("button", { name: "确认注销" }));
    await waitFor(() => expect(requests()).toHaveLength(1));
  });
});

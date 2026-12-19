import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AuthProvider, LoginPage } from "../features/auth/AuthContext";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderLogin(onLogin: (password: string) => Response) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/auth/login")) {
      return onLogin(String(JSON.parse(String(init?.body)).password));
    }
    return response({ authenticated: false, csrfToken: null });
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<QueryClientProvider client={new QueryClient()}><AuthProvider><LoginPage /></AuthProvider></QueryClientProvider>);
  return fetchMock;
}

describe("登录页", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  // 报错以前是条件渲染的，读屏用户按下登录后什么也听不到——页面看着没反应。
  it("登录失败会被读屏播报，并标记出错的是密码框", async () => {
    renderLogin(() => response({ detail: "密码不正确" }, 401));

    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "automedia" } });
    fireEvent.change(screen.getByLabelText("密码"), { target: { value: "错的" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("密码不正确");
    expect(screen.getByLabelText("密码")).toHaveAttribute("aria-invalid", "true");
  });

  // 空密码以前是把按钮置灰，深色底上看起来像坏了。
  it("空密码时按钮仍可按，按下去说清楚缺什么", async () => {
    const fetchMock = renderLogin(() => response({}, 200));

    const submit = screen.getByRole("button", { name: "登录" });
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    expect(screen.getByRole("alert")).toHaveTextContent("请输入用户名");
    expect(screen.getByLabelText("用户名")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByLabelText("密码")).not.toHaveAttribute("aria-invalid");
    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "automedia" } });
    fireEvent.click(submit);

    expect(await screen.findByRole("alert")).toHaveTextContent("请输入密码");
    expect(screen.getByLabelText("用户名")).not.toHaveAttribute("aria-invalid");
    expect(screen.getByLabelText("密码")).toHaveAttribute("aria-invalid", "true");
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/auth/login"))).toBe(false);
  });

  it("能把密码显示出来核对", async () => {
    renderLogin(() => response({}, 200));

    const field = screen.getByLabelText("密码");
    expect(field).toHaveAttribute("type", "password");

    fireEvent.click(screen.getByRole("button", { name: "显示密码" }));
    await waitFor(() => expect(field).toHaveAttribute("type", "text"));

    fireEvent.click(screen.getByRole("button", { name: "隐藏密码" }));
    await waitFor(() => expect(field).toHaveAttribute("type", "password"));
  });
});

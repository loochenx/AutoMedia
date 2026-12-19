import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { Drives } from "../features/system/config/Pan115Panel";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

async function panel(existing: boolean, status: string, exchangeFails = false) {
  let tokens = 0;
  let exchanges = 0;
  const response = (body: unknown, code = 200) => new Response(JSON.stringify(body), {
    status: code, headers: { "Content-Type": "application/json" },
  });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path === "/api/v1/drives") return response(existing
      ? [{ id: "drive", name: "115", kind: "pan115", cookieConfigured: true }] : []);
    if (path === "/api/v1/drives/115/risk-status") return response([]);
    if (path.includes("/qrcode/token")) return response({ uid: `qr-${++tokens}`, time: "1", sign: "sig", app: "web" });
    if (path.includes("/qrcode/status")) return response({ status });
    if (path.includes("/qrcode/cookie")) {
      exchanges++;
      return response(exchangeFails ? { detail: "凭证换取失败，请重新扫码" } : { message: "已登录" }, exchangeFails ? 502 : 200);
    }
    return response({});
  }));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter><Drives /></MemoryRouter>
  </QueryClientProvider>);
  if (!existing) fireEvent.click(await screen.findByRole("button", { name: "添加网盘" }));
  if (existing) fireEvent.click(await screen.findByText("更换登录"));
  const button = await screen.findByRole("button", { name: existing ? "重新扫码" : "扫码登录" });
  fireEvent.click(button);
  return { button, tokens: () => tokens, exchanges: () => exchanges };
}

it.each([false, true])("二维码过期后可在当前页面重新生成（已有账号：%s）", async existing => {
  const view = await panel(existing, "expired");
  await screen.findByText("二维码已过期");
  expect(view.button).toBeEnabled();
  fireEvent.click(view.button);
  await waitFor(() => expect(view.tokens()).toBe(2));
});

it.each([false, true])("换取凭证失败后可重新扫码且不自动重复提交（已有账号：%s）", async existing => {
  const view = await panel(existing, "confirmed", true);
  await screen.findByText("凭证换取失败，请重新扫码");
  expect(view.exchanges()).toBe(1);
  expect(view.button).toBeEnabled();
  fireEvent.click(view.button);
  await waitFor(() => expect(view.exchanges()).toBe(2));
});

it.each([false, true])("二维码图片失败后生成入口恢复（已有账号：%s）", async existing => {
  const view = await panel(existing, "pending");
  fireEvent.error(await screen.findByRole("img", { name: /登录二维码/ }));
  await screen.findByText("二维码加载失败，请重新生成");
  expect(view.button).toBeEnabled();
});

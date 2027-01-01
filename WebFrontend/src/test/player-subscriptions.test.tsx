import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { PlayerSubscriptionSettings } from "../features/system/config/PlayerSubscriptionSettings";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

function setup(stored = false, failSave = false, unconfirmed = false, runtimeStatus = "unavailable") {
  let state = { name: "AutoMedia", username: "automedia", enabled: false, allowRemove:false, runtimeStatus, storedEnabled:stored, storedAllowRemove:stored, tokenLifetimeDays:30 };
  const fetcher = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "PUT") {
      if (failSave) return Response.json({ detail: "保存失败" }, { status: 500 });
      if (!unconfirmed) state = { ...state, storedEnabled:false, storedAllowRemove:false };
    }
    return Response.json(state);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <PlayerSubscriptionSettings />
  </QueryClientProvider>);
  return fetcher;
}

it("不把管理登录、旧开关或地址当作可用播放器入口", async () => {
  const fetcher = setup();
  expect(await screen.findByText(/暂不支持从播放器/)).toBeVisible();
  expect(screen.queryByRole("switch")).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByText(/automedia|登录密码相同/i)).toBeNull();
  expect(fetcher.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
});

it("旧开关只能明确关闭，收到持久化结果才更新", async () => {
  const fetcher = setup(true);
  expect(await screen.findByText("旧版订阅开关已保存，但未生效。")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "关闭旧版开关" }));
  expect(await screen.findByText("旧版开关已关闭，已有订阅未变更")).toBeVisible();
  expect(screen.queryByRole("button", { name: "关闭旧版开关" })).toBeNull();
  const calls = fetcher.mock.calls.filter(([, init]) => init?.method === "PUT");
  expect(calls).toHaveLength(1);
  expect(JSON.parse(String(calls[0][1]?.body))).toEqual({enabled:false, allowRemove:false});
});

it.each([[true,false,"保存失败"],[false,true,"未能确认旧版开关已关闭"]] as const)("不能把失败或未落实的写入显示为成功 (%s/%s)", async (fails, unconfirmed, message) => {
  setup(true, fails, unconfirmed);
  fireEvent.click(await screen.findByRole("button", { name:"关闭旧版开关" }));
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.getByRole("button", {name:"关闭旧版开关"})).toBeEnabled();
  expect(screen.queryByText("旧版开关已关闭，已有订阅未变更")).toBeNull();
});

it("前后端不匹配不能把旧偏好误认作运行能力",async () => {
  setup(true, false, false, "unknown");
  expect(await screen.findByText(/未能确认播放器订阅状态/)).toBeVisible();
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByRole("switch")).toBeNull();
});

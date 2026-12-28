import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { PlayerSubscriptionSettings } from "../features/system/config/PlayerSubscriptionSettings";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

function setup(enabled = false, failSave = false) {
  let state = { name: "AutoMedia", username: "automedia", enabled, allowRemove: enabled, tokenLifetimeDays: 30 };
  const fetcher = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "PUT") {
      if (failSave) return new Response(JSON.stringify({ detail: "保存失败" }), { status: 503, headers: { "Content-Type": "application/json" } });
      state = { ...state, ...JSON.parse(String(init.body)) };
    }
    return new Response(JSON.stringify(state), { headers: { "Content-Type": "application/json" } });
  });
  vi.stubGlobal("fetch", fetcher);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <PlayerSubscriptionSettings />
  </QueryClientProvider>);
  return fetcher;
}

it("展示已确定的连接信息，关闭入口时不能开启移除", async () => {
  setup();
  expect(await screen.findByText("AutoMedia")).toBeInTheDocument();
  expect(screen.getByText("automedia")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "复制地址" })).toBeInTheDocument();
  expect(screen.getByRole("switch", { name: "允许播放器取消订阅" })).toBeDisabled();
  expect(screen.queryByText(/开启后取消会同步停止对应订阅，已入库文件保留/)).toBeNull();
  expect(screen.getByText(/与 AutoMedia 登录密码相同 · 30 天/)).toBeInTheDocument();
  expect(screen.queryByLabelText("密码")).not.toBeInTheDocument();
});

it("停用同时关闭同步移除，并以服务端返回值刷新界面", async () => {
  const fetcher = setup(true);
  const toggle = await screen.findByRole("switch", { name: "启用播放器订阅" });
  expect(screen.getByText(/开启后取消会同步停止对应订阅，已入库文件保留/)).toBeInTheDocument();
  fireEvent.click(toggle);
  await waitFor(() => expect(toggle).not.toBeChecked());
  expect(screen.getByRole("switch", { name: "允许播放器取消订阅" })).not.toBeChecked();
  const call = fetcher.mock.calls.find(([, init]) => init?.method === "PUT");
  expect(JSON.parse(String(call?.[1]?.body))).toEqual({ enabled: false, allowRemove: false });
});

it("保存失败保留当前开关并显示错误", async () => {
  setup(false, true);
  fireEvent.click(await screen.findByRole("switch", { name: "启用播放器订阅" }));
  expect(await screen.findByText("保存失败")).toBeInTheDocument();
  expect(screen.getByRole("switch", { name: "启用播放器订阅" })).not.toBeChecked();
});

it("撤销登录需确认且不发送订阅删除请求", async () => {
  const fetcher = setup(true);
  expect(screen.queryByText("播放器会话管理")).toBeNull();
  fireEvent.click(await screen.findByRole("button", { name: "断开所有播放器登录" }));
  expect(screen.getByRole("dialog")).toBeInTheDocument();
  expect(fetcher.mock.calls.some(([,init]) => init?.method === "DELETE")).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "断开登录" }));
  expect(await screen.findByText("播放器登录已断开")).toBeInTheDocument();
  const call = fetcher.mock.calls.find(([, init]) => init?.method === "DELETE");
  expect(call?.[0]).toBe("/api/v1/player-subscriptions/sessions");
});

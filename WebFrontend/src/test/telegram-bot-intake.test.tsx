import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TelegramBot } from "../pages/configServices";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPanel(settings: Record<string, unknown>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const path = String(input).split("?")[0];
    if (path === "/api/v1/settings") return response(settings);
    return response({ status: "ok" });
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/config?tab=bot"]}><TelegramBot /></MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

// 发通知只往你自己的聊天里写；收消息是反过来的一条路——从聊天窗口一直通到
// 115 转存。所以这道开关自己单独一个，和通知不共用。
describe("Telegram Bot 收消息", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("没填 Chat ID 就不给开", async () => {
    renderPanel({ tgBotTokenConfigured: true, tgChatId: "", enableTgIntake: false, adminBaseURL: "" });
    // Chat ID 就是白名单本身。没有它，「只认一个聊天」这条约束无处可依。
    expect(await screen.findByLabelText("接收转发的消息并补集")).toBeDisabled();
  });

  it("开关和网页地址跟着这一次保存一起写出去", async () => {
    const fetchMock = renderPanel({
      tgBotTokenConfigured: true, tgChatId: "555", enableTgIntake: false, adminBaseURL: "",
    });
    fireEvent.click(await screen.findByLabelText("接收转发的消息并补集"));
    fireEvent.change(screen.getByLabelText("网页地址"), {
      target: { value: "http://192.168.0.4:1158" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保存设置" }));

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([, init]) => (init as RequestInit)?.method === "PATCH");
      expect(call).toBeTruthy();
      expect(JSON.parse(String((call![1] as RequestInit).body))).toMatchObject({
        enableTgIntake: true,
        adminBaseURL: "http://192.168.0.4:1158",
      });
    });
  });

  it("已经开着的时候，读回来就是开着的", async () => {
    renderPanel({
      tgBotTokenConfigured: true, tgChatId: "555",
      enableTgIntake: true, adminBaseURL: "http://192.168.0.4:1158",
    });
    expect(await screen.findByLabelText("接收转发的消息并补集")).toBeChecked();
    expect(screen.getByLabelText("网页地址")).toHaveValue("http://192.168.0.4:1158");
  });
});

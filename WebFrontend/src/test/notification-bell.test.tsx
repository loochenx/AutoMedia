import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AppShell } from "../app/shell/AppShell";

vi.mock("../features/auth/AuthContext", () => ({ useAuth: () => ({ logout: vi.fn() }) }));
vi.mock("../app/shell/ConnectionAlert", () => ({ ConnectionAlert: () => null }));

const failure = {
  id: "job:abc",
  title: "检索资源 · 将夜 S01E06",
  functionLabel: "检索",
  updatedAt: "2026-08-31T02:00:00+00:00",
  unread: true,
  error: { code: "readtimeout", message: "PanSou 读取超时" },
};

const circuit = {
  id: "pan115:d1:circuit",
  tone: "warning",
  message: "我的115 触发 115 风控，请求已暂停等待冷却",
  href: "/config?tab=115",
};

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderShell(payload: Record<string, unknown>, failRead: () => boolean = () => false) {
  // 标已读之后铃铛得看见新的答案，所以这份桩是有状态的：POST 一到就把
  // 未读清成 0，跟真接口一样。
  let current = payload;
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).split("?")[0];
    if (path === "/api/v1/notifications" && (init?.method || "GET") === "GET") {
      if (failRead()) return response({ detail: "通知暂不可用" }, 503);
      return response(current);
    }
    if (path === "/api/v1/notifications/read") {
      current = {
        ...current,
        unread: 0,
        items: ((current.items || []) as Record<string, unknown>[])
          .map((item) => ({ ...item, unread: false })),
      };
      return response({ unread: 0, readBefore: "2026-08-31T02:00:00+00:00" });
    }
    if (path === "/api/v1/notifications/clear" && init?.method === "POST") {
      current = { ...current, unread: 0, items: [] };
      return response({ unread: 0, readBefore: "2026-08-31T02:00:00+00:00" });
    }
    return response({});
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/dashboard"]}>
        <AppShell><p>页面内容</p></AppShell>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

describe("通知铃铛", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("未读数进名字，不只是一个红点", async () => {
    renderShell({ unread: 2, items: [failure], conditions: [] });

    const bell = await screen.findByRole("button", { name: "通知，2 条未读" });
    expect(bell.querySelector(".bell-dot")).not.toBeNull();
    expect(document.querySelector(".app-topbar .notify-bell")).toBe(bell);
    expect(document.querySelectorAll(".bell-dot")).toHaveLength(1);
  });

  it("一条未读都没有时，名字里不多一句，红点也不在", async () => {
    renderShell({ unread: 0, items: [{ ...failure, unread: false }], conditions: [] });

    const bell = await screen.findByRole("button", { name: "通知" });
    expect(bell.querySelector(".bell-dot")).toBeNull();
    expect(screen.queryByRole("button", { name: "更多导航" })).toBeNull();
  });

  it("面板把「还没好」和「发生过」分成两组", async () => {
    renderShell({ unread: 1, items: [failure], conditions: [circuit] });
    fireEvent.click(await screen.findByRole("button", { name: "通知，1 条未读" }));

    expect(await screen.findByRole("region", { name: "实时告警" })).toBeInTheDocument();
    expect(screen.getByText(circuit.message)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "历史通知" })).toBeInTheDocument();
    const item = screen.getByText(failure.title).closest("button") as HTMLElement;
    expect(item.className).toContain("unread");
    // 失败原因要写在条目上：点进去才知道为什么，铃铛就只是个计数器。
    expect(item).toHaveTextContent("PanSou 读取超时");
  });

  it("熔断这类现状不占未读数，红点不为它亮", async () => {
    renderShell({ unread: 0, items: [], conditions: [circuit] });
    fireEvent.click(await screen.findByRole("button", { name: "通知" }));

    expect(await screen.findByText(circuit.message)).toBeInTheDocument();
    expect(document.querySelectorAll(".bell-dot")).toHaveLength(0);
    // 没有未读就没有可标的东西，那个按钮不该出现。
    expect(screen.queryByRole("button", { name: /全部标为已读/ })).toBeNull();
  });

  it("标为已读之后红点消失，条目还在", async () => {
    const fetchMock = renderShell({ unread: 1, items: [failure], conditions: [] });
    fireEvent.click(await screen.findByRole("button", { name: "通知，1 条未读" }));
    fireEvent.click(await screen.findByRole("button", { name: /全部标为已读/ }));

    await waitFor(() => {
      expect(fetchMock.mock.calls.some(([path, init]) =>
        String(path) === "/api/v1/notifications/read"
        && (init as RequestInit)?.method === "POST")).toBe(true);
      expect(document.querySelectorAll(".bell-dot")).toHaveLength(0);
    });
    expect(screen.getByText(failure.title)).toBeInTheDocument();
    expect(screen.getByText(failure.title).closest("button")?.className)
      .not.toContain("unread");
  });

  it("已读通知仍可清空，实时告警继续显示", async () => {
    renderShell({ unread: 0, items: [{ ...failure, unread: false }], conditions: [circuit] });
    fireEvent.click(await screen.findByRole("button", { name: "通知" }));
    fireEvent.click(await screen.findByRole("button", { name: "清空通知" }));

    fireEvent.click(await screen.findByRole("button", { name: "确认清空" }));
    await waitFor(() => expect(screen.queryByText(failure.title)).toBeNull());
    expect(screen.getByText(circuit.message)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "清空通知" })).toBeNull();
  });

  it("通知请求失败时可以重试", async () => {
    let unavailable = true;
    renderShell({ unread: 0, items: [], conditions: [] }, () => unavailable);
    fireEvent.click(await screen.findByRole("button", { name: "通知" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("通知暂不可用");
    expect(screen.queryByText("暂无通知")).not.toBeInTheDocument();
    unavailable = false;
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(await screen.findByText("暂无通知")).toBeInTheDocument();
  });
});

it("全部已读绑定当前快照，不会吞掉后来通知", async () => {
  const fetchMock = renderShell({unread:1,through:27,items:[failure],conditions:[]});
  fireEvent.click(await screen.findByRole("button",{name:"通知，1 条未读"}));
  fireEvent.click(await screen.findByRole("button",{name:/全部标为已读/}));
  await waitFor(()=>expect(fetchMock.mock.calls.some(([p,i])=>String(p)==="/api/v1/notifications/read?through=27" && i?.method==="POST")).toBe(true));
});

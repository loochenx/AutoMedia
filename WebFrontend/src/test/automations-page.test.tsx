import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AutomationsPage } from "../pages/AutomationsPage";

const plans = [
  { id: "emby.sync", cron: "0 5 * * *", enabled: true, nextRunAt: "2026-08-29T05:00:00+08:00" },
  { id: "temp.organize", cron: "40 4 * * *", enabled: true, nextRunAt: "2026-08-29T04:40:00+08:00" },
];

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPage() {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    calls.push(`${init?.method || "GET"} ${path}`);
    if (path === "/api/v1/automations") return response(plans);
    return response({ status: "ok" });
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <AutomationsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return calls;
}

describe("自动化计划", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  // 这条自动化从「只删空文件夹」扩成了「认领、去重、补库」，名字必须跟着变，
  // 否则用户按名字判断它会做什么，判断的是上一个版本。
  it("临时目录那条叫「整理」，不再叫「清理」", async () => {
    renderPage();
    expect(await screen.findByText("整理 115 临时目录")).toBeTruthy();
    expect(screen.queryByText(/清理 115/)).toBeNull();
  });

  it("「立即运行」按 id 打到后端，手动和定时走同一条路", async () => {
    const calls = renderPage();
    await screen.findByText("整理 115 临时目录");
    fireEvent.click(screen.getAllByText("立即运行")[1]);
    await screen.findByText("整理 115 临时目录");
    expect(calls.some((call) => call === "POST /api/v1/automations/temp.organize/run")).toBe(true);
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AutomationsPage } from "../pages/AutomationsPage";

const operations = {
  items: [
    {
      id: "emby.sync", group: "media", schedulable: true, danger: false, available: true,
      cron: "0 5 * * *", enabled: true, nextRunAt: "2026-08-29T05:00:00+08:00",
      active: null,
      lastRun: { jobId: "job-1", state: "succeeded", source: "scheduled", completedAt: "2026-08-29T05:02:00+08:00" },
    },
    {
      id: "temp.organize", group: "maintenance", schedulable: true, danger: false, available: true,
      cron: "40 4 * * *", enabled: true, nextRunAt: "2026-08-29T04:40:00+08:00",
      active: null, lastRun: null,
    },
    // 不可定时的作业也在同一条接口里，自动化页只挑 schedulable 的显示。
    {
      id: "strm.generate.apply", group: "maintenance", schedulable: false, danger: true,
      available: true, cron: null, enabled: null, nextRunAt: null,
      active: null, lastRun: null,
    },
  ],
};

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
    if (path === "/api/v1/operations") return response(operations);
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

  it("不可定时的作业不出现在这一页", async () => {
    renderPage();
    await screen.findByText("整理 115 临时目录");
    expect(screen.queryByText("全量生成 STRM（写入）")).toBeNull();
  });

  it("上次执行跑成什么样要看得见，没跑过也要说清楚", async () => {
    renderPage();
    await screen.findByText("整理 115 临时目录");
    expect(screen.getByText(/上次.*成功.*定时触发/)).toBeTruthy();
    expect(screen.getByText(/30 天内没跑过/)).toBeTruthy();
  });

  it("「立即运行」按 id 打到后端，手动和定时走同一条路", async () => {
    const calls = renderPage();
    await screen.findByText("整理 115 临时目录");
    fireEvent.click(screen.getAllByText("立即运行")[1]);
    await screen.findByText("整理 115 临时目录");
    expect(calls.some((call) => call === "POST /api/v1/operations/temp.organize/run")).toBe(true);
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JobsPage } from "../features/jobs/pages/JobsPage";
import { MaintenancePage } from "../features/system/pages/MaintenancePage";
import { RuntimeSettings } from "../features/system/config/RuntimePanels";

type Call = { path: string; method: string; body: string | null };

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function stubFetch(routes: Record<string, unknown>) {
  const calls: Call[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    calls.push({
      path,
      method: (init?.method || "GET").toUpperCase(),
      body: typeof init?.body === "string" ? init.body : null,
    });
    for (const [prefix, payload] of Object.entries(routes)) {
      if (path === prefix || path.startsWith(`${prefix}?`)) return response(payload);
    }
    return response({});
  }));
  vi.stubGlobal("localStorage", { getItem: vi.fn(() => null), setItem: vi.fn() });
  return calls;
}

function wrap(children: React.ReactNode, entry: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>{children}</MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("STRM 维护入口", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  // 「全量生成 STRM（写入）」会真的写本地媒体盘，却曾经和「清空已完成」并排
  // 挂在任务中心的页头里。队列页只该有属于队列的动作。
  it("任务中心页头只剩队列自己的动作", async () => {
    stubFetch({ "/api/v1/jobs/summary": {}, "/api/v1/jobs": { items: [] } });
    wrap(<JobsPage />, "/jobs?state=done");

    fireEvent.click(await screen.findByRole("button", { name: "更多操作" }));
    expect(screen.getByRole("menuitem", { name: "清理已完成记录" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "维护" })).toBeNull();
    expect(screen.queryByText("重建 STRM")).toBeNull();
    expect(screen.queryByText("STRM 孤儿清单")).toBeNull();
  });

  it("孤儿清单默认不勾非本服务写入的文件", async () => {
    const calls = stubFetch({
      "/api/v1/operations": { items: [] },
      "/api/v1/system/strm/orphans": {
        items: [
          { path: "/media/剧集/旧集.strm", cloudPath: "/Media/a.mkv", reason: "missing_cloud_file", detectedAt: "" },
          { path: "/media/剧集/别人的.strm", cloudPath: "", reason: "foreign", detectedAt: "" },
        ],
      },
      "/api/v1/system/strm/orphans/delete": { deleted: 1, rejected: [] },
    });
    wrap(<MaintenancePage />, "/maintenance");

    fireEvent.click(await screen.findByRole("button", { name: /^STRM 孤儿清单$/ }));
    expect(await screen.findByText("/media/剧集/别人的.strm")).toBeInTheDocument();
    expect(screen.getByText("非本服务写入")).toBeInTheDocument();

    // 只选可安全删除的那一条：别人写的 .strm 可能指向我们管不着的目录。
    fireEvent.click(screen.getByRole("button", { name: "选中可安全删除的 1 个" }));
    fireEvent.click(screen.getByRole("button", { name: "删除所选（1）" }));
    fireEvent.click(await screen.findByRole("button", { name: "确认删除" }));
    await waitFor(() => expect(calls).toContainEqual({
      path: "/api/v1/system/strm/orphans/delete", method: "POST",
      body: JSON.stringify({ paths: ["/media/剧集/旧集.strm"] }),
    }));
    expect(await screen.findByText("已删除 1 个 STRM 文件")).toBeInTheDocument();
  });

  it("改完重定向地址，保存后当场提示重建", async () => {
    const calls = stubFetch({
      "/api/v1/settings": { redirectBaseURL: "http://old.example.com" },
      "/api/v1/drives": [],
    });
    wrap(<RuntimeSettings tab="paths" />, "/config?tab=paths");

    const field = await screen.findByLabelText("重定向地址");
    fireEvent.change(field, { target: { value: "https://new.example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "保存设置" }));

    const rebuild = await screen.findByRole("button", { name: "立即重建 STRM" });
    fireEvent.click(rebuild);
    // 就近的快捷入口，走的仍是「计划与维护」那条统一路径。
    await waitFor(() => expect(calls).toContainEqual({
      path: "/api/v1/operations/strm.rebuild/run", method: "POST", body: null,
    }));
    // 重建排上了，提示就该消失，否则会一直挂在那儿。
    await waitFor(() => expect(
      screen.queryByRole("button", { name: "立即重建 STRM" }),
    ).toBeNull());
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JobsPage } from "../pages/JobsPage";
import { SettingsPage } from "../pages/SettingsPage";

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

async function openMaintenance() {
  fireEvent.click(await screen.findByRole("button", { name: "维护" }));
}

describe("STRM 维护入口", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("任务中心的维护菜单排出全量生成与重建作业", async () => {
    const calls = stubFetch({ "/api/v1/jobs/summary": {}, "/api/v1/jobs": { items: [] } });
    wrap(<JobsPage />, "/jobs");

    await openMaintenance();
    fireEvent.click(screen.getByRole("menuitem", { name: "全量生成 STRM（预览）" }));
    await waitFor(() => expect(calls).toContainEqual({
      path: "/api/v1/system/strm/generate", method: "POST",
      body: JSON.stringify({ mode: "preview" }),
    }));

    // 写入档要先问一句，而且只发 apply——接管别的工具的文件界面上没有入口。
    await openMaintenance();
    fireEvent.click(screen.getByRole("menuitem", { name: "全量生成 STRM（写入）" }));
    fireEvent.click(await screen.findByRole("button", { name: "开始生成" }));
    await waitFor(() => expect(calls).toContainEqual({
      path: "/api/v1/system/strm/generate", method: "POST",
      body: JSON.stringify({ mode: "apply" }),
    }));
    expect(calls.every((call) => !String(call.body).includes("takeover"))).toBe(true);

    await openMaintenance();
    fireEvent.click(screen.getByRole("menuitem", { name: "重建元数据" }));
    await waitFor(() => expect(calls).toContainEqual({
      path: "/api/v1/system/metadata/rebuild", method: "POST", body: null,
    }));

    await openMaintenance();
    fireEvent.click(screen.getByRole("menuitem", { name: "强制重刮元数据" }));
    fireEvent.click(await screen.findByRole("button", { name: "覆盖重刮" }));
    await waitFor(() => expect(calls).toContainEqual({
      path: "/api/v1/system/metadata/rebuild", method: "POST",
      body: JSON.stringify({ force: true }),
    }));
  });

  it("孤儿清单默认不勾非本服务写入的文件", async () => {
    const calls = stubFetch({
      "/api/v1/jobs/summary": {},
      "/api/v1/jobs": { items: [] },
      "/api/v1/system/strm/orphans": {
        items: [
          { path: "/media/剧集/旧集.strm", cloudPath: "/Media/a.mkv", reason: "missing_cloud_file", detectedAt: "" },
          { path: "/media/剧集/别人的.strm", cloudPath: "", reason: "foreign", detectedAt: "" },
        ],
      },
      "/api/v1/system/strm/orphans/delete": { deleted: 1, rejected: [] },
    });
    wrap(<JobsPage />, "/jobs");

    await openMaintenance();
    fireEvent.click(screen.getByRole("menuitem", { name: "STRM 孤儿清单" }));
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
    wrap(<SettingsPage />, "/config?section=runtime&tab=paths");

    const field = await screen.findByLabelText("公开重定向地址");
    fireEvent.change(field, { target: { value: "https://new.example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "保存设置" }));

    const rebuild = await screen.findByRole("button", { name: "立即重建 STRM" });
    fireEvent.click(rebuild);
    await waitFor(() => expect(calls).toContainEqual({
      path: "/api/v1/system/strm/rebuild", method: "POST", body: null,
    }));
    // 重建排上了，提示就该消失，否则会一直挂在那儿。
    await waitFor(() => expect(
      screen.queryByRole("button", { name: "立即重建 STRM" }),
    ).toBeNull());
  });
});

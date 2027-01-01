import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TempImportPage } from "../features/temp-import/pages/TempImportPage";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), { headers: { "Content-Type": "application/json" } });
}

it("后处理失败显示原原因与作业入口，不谎称可重试已执行的文件", async () => {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/v1/settings") return response({ tempDir: "/自定义临时目录/" });
    if (url.endsWith("/runs/latest") || url.endsWith("/runs/run-1")) {
      return response({ runId: "run-1", state: "failed", counts: { failed: 1 } });
    }
    if (url.includes("/groups?")) {
      return response({ total: 1, offset: 0, items: [{
        groupId: "group-1", folder: "电影/作品", query: "作品", status: "failed",
        reason: "元数据整理失败：抓取 NFO 失败", fileCount: 1, revision: 1,
        candidates: [], jobId: "apply-1",
      }] });
    }
    if (url.endsWith("/groups/group-1")) {
      return response({
        groupId: "group-1", folder: "电影/作品", query: "作品", status: "failed",
        reason: "元数据整理失败：抓取 NFO 失败", fileCount: 1, revision: 1,
        candidates: [], jobId: "apply-1", files: [],
      });
    }
    throw new Error(`unexpected request: ${url}`);
  }));

  render(<MemoryRouter><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <TempImportPage />
  </QueryClientProvider></MemoryRouter>);

  expect(await screen.findByText(/元数据整理失败：抓取 NFO 失败/)).toBeInTheDocument();
  expect(await screen.findByText("/自定义临时目录/人工入库")).toBeInTheDocument();
  expect(screen.queryByText("/MediaTemp/人工入库")).toBeNull();
  expect(screen.getByRole("button", { name: "收起" })).toHaveAttribute("aria-expanded", "true");
  expect(await screen.findByRole("link", { name: "查看关联入库作业" })).toHaveAttribute("href", "/jobs/apply-1");
  expect(screen.queryByRole("button", { name: "重试未执行项" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "本组入库" })).not.toBeInTheDocument();
});

it("收起或切换筛选后重新打开旧分组，始终保持原事实只读", async () => {
  const group = { groupId: "group-1", folder: "待识别", status: "needs_identification", fileCount: 0, candidates: [], files: [], revision: 1 };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/settings")) return response({ tempDir: "/MediaTemp" });
    if (url.endsWith("/runs/latest") || url.endsWith("/runs/run-1")) return response({ runId: "run-1", state: "succeeded" });
    if (url.endsWith("/groups/group-1")) return response(group);
    if (url.includes("/groups?")) return response({ total: 1, offset: 0, items: [group] });
    throw new Error(`unexpected request: ${url}`);
  }));
  render(<MemoryRouter><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <TempImportPage />
  </QueryClientProvider></MemoryRouter>);
  expect(await screen.findByText("当前没有可安全提交的操作。请核对原记录。")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "收起" }));
  fireEvent.click(screen.getByRole("button", { name: /^全部$/ }));
  fireEvent.click(await screen.findByRole("button", { name: "选择作品" }));
  expect(await screen.findByText("当前没有可安全提交的操作。请核对原记录。")).toBeInTheDocument();
  expect(screen.queryByRole("button",{name:"本组入库"})).toBeNull();
});

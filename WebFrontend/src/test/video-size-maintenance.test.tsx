import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { VideoSizeMaintenance } from "../components/VideoSizeMaintenance";
import { AssetInventoryPage } from "../pages/AssetInventoryPage";

const endpoint = "/api/v1/assets/roots/root-1/video-size-maintenance";
type SummaryFixture = {
  enabled: boolean; autoPublish: boolean; state: string; coverageCount: number; strmCount: number; pendingCount: number;
  observedAt: string | null; earliestExpiresAt: string | null; nextCheckAt: string | null; lastError: string | null;
  lastJob: { jobId: string; state: string } | null;
  publication: { generation: string; state: string; relayConfirmedAt: string | null } | null;
};
const valid: SummaryFixture = {
  enabled: true, autoPublish: false, state: "valid", coverageCount: 9, strmCount: 10, pendingCount: 1,
  observedAt: "2026-10-17T06:00:00Z", earliestExpiresAt: "2026-10-22T06:00:00Z", nextCheckAt: "2026-10-18T06:00:00Z",
  lastError: null, lastJob: { jobId: "job-size", state: "succeeded" },
  publication: { generation: "g-12", state: "confirmed", relayConfirmedAt: "2026-10-17T06:01:00Z" },
};

function response(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
}
function wrap(children: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { client, ...render(<QueryClientProvider client={client}><MemoryRouter>{children}</MemoryRouter></QueryClientProvider>) };
}
function stubSummary(summary: SummaryFixture = valid) {
  const calls: { path: string; method: string; body?: string }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input), method = init?.method || "GET";
    calls.push({ path, method, body: init?.body as string | undefined });
    if (path === endpoint && method === "GET") return response(summary);
    if (path === endpoint && method === "PUT") return response({ ...summary, ...JSON.parse(String(init?.body)) });
    if (path === `${endpoint}/run` && method === "POST") return response({ jobId: "job-run", state: "queued" }, 202);
    throw new Error(`Unexpected request: ${method} ${path}`);
  }));
  return calls;
}

describe("原视频大小维护", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("显示覆盖、采集状态、发布代次和失败原因", async () => {
    const calls = stubSummary({ ...valid, state: "failed", lastError: "大小保护未就绪，请查看作业" });
    wrap(<VideoSizeMaintenance rootId="root-1" />);
    expect(await screen.findByText("核验失败")).toBeTruthy();
    expect(screen.getByText("已覆盖", { selector: "span" })).toHaveTextContent("9 / 10");
    expect(screen.getByText(/发布状态：已确认/)).toBeTruthy();
    expect(screen.getByText("发布诊断", { selector: "summary" })).toBeTruthy();
    expect(screen.queryByText(/当前发布代次/)).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("大小保护未就绪，请查看作业");
    expect(calls).toContainEqual(expect.objectContaining({ path: endpoint, method: "GET" }));
  });

  it("保存启停策略，并在首次自动发布前确认影响", async () => {
    const calls = stubSummary();
    wrap(<VideoSizeMaintenance rootId="root-1" />);
    const autoPublish = await screen.findByRole("switch", { name: "自动向 Drivemby 更新大小元数据" });
    fireEvent.click(autoPublish);
    fireEvent.click(screen.getByRole("button", { name: "保存维护策略" }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText(/同步到 Drivemby/)).toBeTruthy();
    fireEvent.click(dialog.getByRole("button", { name: "确认启用并保存" }));
    await waitFor(() => expect(calls).toContainEqual({ path: endpoint, method: "PUT", body: JSON.stringify({ enabled: true, autoPublish: true }) }));
  });

  it("部分与全量核验都走异步作业接口", async () => {
    const calls = stubSummary();
    wrap(<VideoSizeMaintenance rootId="root-1" />);
    await screen.findByText("大小已核验");
    fireEvent.click(screen.getByRole("button", { name: "核验并更新大小" }));
    await waitFor(() => expect(calls).toContainEqual({ path: `${endpoint}/run`, method: "POST", body: JSON.stringify({ renewAll: false }) }));
    fireEvent.click(screen.getByRole("button", { name: "重新核验全部大小" }));
    await waitFor(() => expect(calls).toContainEqual({ path: `${endpoint}/run`, method: "POST", body: JSON.stringify({ renewAll: true }) }));
  });

  it("未知采集时间不误报为大小已核验", async () => {
    stubSummary({ ...valid, observedAt: null, earliestExpiresAt: null, nextCheckAt: null });
    wrap(<VideoSizeMaintenance rootId="root-1" />);
    expect(await screen.findByText(/最近采集：待核验/)).toBeTruthy();
    expect(screen.queryByText("大小已核验")).toBeNull();
  });

  it("用户编辑策略后，后台刷新不覆盖未保存草稿", async () => {
    const calls = stubSummary();
    const { client } = wrap(<VideoSizeMaintenance rootId="root-1" />);
    const autoPublish = await screen.findByRole("switch", { name: "自动向 Drivemby 更新大小元数据" });
    fireEvent.click(autoPublish);
    expect(autoPublish).toBeChecked();
    await client.invalidateQueries({ queryKey: ["asset-inventory", "video-size-maintenance", "root-1"] });
    await waitFor(() => expect(calls.filter((call) => call.path === endpoint && call.method === "GET").length).toBeGreaterThan(1));
    expect(autoPublish).toBeChecked();
  });

  it("未知维护状态显示安全文案", async () => {
    stubSummary({ ...valid, state: "future_state" });
    wrap(<VideoSizeMaintenance rootId="root-1" />);
    expect(await screen.findByText("状态待核验")).toBeTruthy();
  });

  it("未知发布状态不显示内部枚举", async () => {
    stubSummary({ ...valid, publication: { generation: "g-12", state: "future_publication", relayConfirmedAt: "2026-10-17T06:01:00Z" } });
    wrap(<VideoSizeMaintenance rootId="root-1" />);
    expect(await screen.findByText(/发布状态：状态待核验/)).toBeTruthy();
    expect(screen.queryByText("future_publication")).toBeNull();
  });

  it("后端未声明支持时，资产页不读取维护接口", async () => {
    const root = { id: "root-1", path: "/media", health: "healthy", reason: "", inventoryState: "current", counts: {}, quarantinedCount: 0, issueCount: 0, publishedScanId: null, latestScan: null, lastCompleteAt: null, isFresh: true, schedule: { enabled: 0, intervalSeconds: 900, nextScanAt: null } };
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input); calls.push(path);
      if (path === "/api/v1/assets/overview") return response({ configuredPath: "/media", roots: [root], activeJobs: [], recentJobs: [] });
      if (path.includes("/scans?")) return response([]);
      if (path.includes("/assets?")) return response({ total: 0, items: [] });
      throw new Error(`Unexpected request: ${path}`);
    }));
    wrap(<AssetInventoryPage />);
    await screen.findByText("媒体目录");
    await waitFor(() => expect(calls.some((path) => path.includes("video-size-maintenance"))).toBe(false));
    expect(screen.queryByText("原视频大小维护")).toBeNull();
  });
});

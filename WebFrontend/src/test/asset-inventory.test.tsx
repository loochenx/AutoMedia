import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MaintenancePage } from "../features/system/pages/MaintenancePage";
import { AssetInventoryPage } from "../features/assets/pages/AssetInventoryPage";
import type { AssetProvenance, InventoryOverview } from "../types";
import { InventoryScheduleToggle } from "../features/assets/components/InventoryScheduleControl";

const scan = { id: "scan-new", status: "published", reason: "", startedAt: "2026-10-16T06:00:00Z", finishedAt: "2026-10-16T06:00:02Z" };
const root = {
  id: "root-1", path: "/media", health: "healthy", reason: "", inventoryState: "unknown",
  counts: { present: 2956, previousPresent: 2956, missingCandidate: 2, missingConfirmed: 3 }, quarantinedCount: 46, issueCount: 46,
  publishedScanId: "scan-new", latestScan: scan, lastCompleteAt: scan.finishedAt, isFresh: true,
  schedule: { enabled: 0, intervalSeconds: 900, nextScanAt: null },
  localChanges: { pendingCount: 0, recentConflicts: [] as { id: string; relativePath: string; operation: "write" | "delete"; errorCode: string; updatedAt: string }[] },
};
type Job = { id: string; kind: string; targetId: string; state: string };
const overview = { configuredPath: "/media", roots: [root], activeJobs: [] as Job[], recentJobs: [] as Job[] };
const observation = { path: "电影/测试 {tmdb-1}/movie.strm", sha256: "abc123".repeat(10), status: "verified", identity: { kind: "movie", tmdbId: 1, season: null, episode: null } };

function response(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
}
function renderPage(options: { data?: typeof overview; fail?: string; maintenance?: boolean; issuePages?: boolean; scans?: typeof scan[]; provenance?: AssetProvenance[] } = {}) {
  const calls: { path: string; method: string; body?: string }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input), method = init?.method || "GET";
    calls.push({ path, method, body: init?.body as string | undefined });
    if (path === "/api/v1/operations") return response({ items: [] });
    if (path === "/api/v1/assets/overview") return options.fail ? response({ detail: options.fail }, 500) : response(options.data || overview);
    if (method === "PUT") return response(root);
    if (method === "POST") return response({ jobId: "job-1", state: "queued", deduplicated: false });
    if (path.includes("/scans?")) return response(options.scans || [scan, { ...scan, id: "scan-old" }]);
    if (path.includes("/issues?")) return response({ total: options.issuePages ? 51 : 1, items: [
      { path: path.includes("offset=50") ? "下一页文件.strm" : "电影/冲突作品/movie.strm", reason: "identity_conflict" },
    ] });
    if (path.includes("/versions")) return response([{ id: "v1", createdAt: scan.finishedAt, observation, provenance: options.provenance }]);
    if (path.includes("/assets?")) return response({ total: 1, items: [{ id: "asset-1", versionId: "v1", state: "present", observation, provenance: options.provenance }] });
    throw new Error(`Unexpected request: ${method} ${path}`);
  }));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter>{options.maintenance ? <MaintenancePage /> : <AssetInventoryPage />}</MemoryRouter>
  </QueryClientProvider>);
  return calls;
}

describe("本地资产索引", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("显示试运行边界、缺失计数和隔离问题", async () => {
    renderPage();
    expect(await screen.findByText("库存待核对")).toBeTruthy();
    expect(screen.getByText(/不参与补集/)).toBeTruthy();
    expect(screen.getByText("疑似缺失", { selector: "span" })).toHaveTextContent("2");
    expect(screen.getByText("累计已确认缺失", { selector: "span" })).toHaveTextContent("3");
    expect(await screen.findByText("媒体身份冲突")).toBeTruthy();
    expect(screen.getByText("定时扫描已停用")).toBeTruthy();
    expect(screen.getByRole("link", { name: "管理扫描计划" })).toHaveAttribute("href", "/system/maintenance?inventoryRoot=root-1");
    expect(screen.queryByRole("switch")).toBeNull();
  });
  it("登记前确认挂载和标识写入，提交冻结配置", async () => {
    const calls = renderPage({ data: { ...overview, roots: [] } });
    fireEvent.click(await screen.findByRole("button", { name: "确认并登记" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText(/\/media.*写入标识文件/)).toBeTruthy();
    expect(calls.some((call) => call.method === "POST")).toBe(false);
    fireEvent.click(dialog.getByRole("button", { name: "已确认挂载，登记目录" }));
    await waitFor(() => expect(calls.some((call) => call.path === "/api/v1/assets/register" && call.method === "POST")).toBe(true));
    expect(JSON.parse(calls.find((call) => call.method === "POST")!.body!)).toEqual({ configuredPath: "/media", mountConfirmed: true });
  });
  it("手动扫描排队，周期刷新单独启用", async () => {
    const calls = renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "扫描目录" }));
    await waitFor(() => expect(calls.some((call) => call.path.endsWith("/root-1/scan") && call.method === "POST")).toBe(true));
    expect(calls.some((call) => call.method === "PUT")).toBe(false);
    cleanup();
    const maintenance = renderPage({ maintenance: true });
    fireEvent.click(await screen.findByRole("button", { name: "启用定时扫描" }));
    expect(maintenance.some(call => call.method === "PUT")).toBe(false);
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "确认启用" }));
    await waitFor(() => expect(maintenance.some((call) => call.path.endsWith("/root-1/schedule") && call.method === "PUT")).toBe(true));
    expect(JSON.parse(maintenance.find((call) => call.method === "PUT")!.body!)).toEqual({ enabled: true });
  });
  it("确认期间目录或计划发生变化不提交旧操作", async () => {
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    const client = new QueryClient();
    const current = root as unknown as InventoryOverview["roots"][number];
    const row = (value: typeof current) => <QueryClientProvider client={client}><InventoryScheduleToggle root={value} /></QueryClientProvider>;
    const view = render(row(current));
    fireEvent.click(screen.getByRole("button", { name: "启用定时扫描" }));
    view.rerender(row({ ...current, path: "/new-media" }));
    expect(screen.queryByRole("button", { name: "确认启用" })).toBeNull();
    expect(within(screen.getByRole("dialog")).getByText("请重新核对目录和计划。")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "返回计划" }));
    expect(fetcher).not.toHaveBeenCalled();
  });
  it("已有作业时禁用重复扫描并提供进度链接", async () => {
    const calls = renderPage({ data: { ...overview, activeJobs: [{ id: "active-job", kind: "asset_inventory_scan", targetId: "root-1", state: "running" }] } });
    expect(await screen.findByRole("button", { name: "扫描目录" })).toBeDisabled();
    expect(screen.getByRole("link", { name: /查看扫描作业/ })).toHaveAttribute("href", "/jobs/active-job");
    expect(calls.some((call) => call.method === "POST")).toBe(false);
  });
  it("问题分页后切换扫描会回到第一页", async () => {
    const calls = renderPage({ issuePages: true });
    await screen.findByText("媒体身份冲突");
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(await screen.findByText("下一页文件.strm")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "扫描历史" }));
    fireEvent.change(screen.getByLabelText("选择扫描记录"), { target: { value: "scan-old" } });
    await waitFor(() => expect(calls.some((call) => call.path.includes("/scans/scan-old/issues?limit=50&offset=0"))).toBe(true));
  });
  it("筛选隔离文件并查看版本，保留只读边界", async () => {
    const calls = renderPage();
    fireEvent.click(within(await screen.findByRole("group", { name: "筛选文件" })).getByRole("button", { name: "待核对" }));
    await waitFor(() => expect(calls.some((call) => call.path.includes("quarantined=true"))).toBe(true));
    fireEvent.click(await screen.findByRole("button", { name: "查看版本" }));
    expect(await screen.findByText("签名已验证", { exact: false })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /修复|删除/ })).toBeNull();
  });
  it("批量消失与过期索引显示待复核并保留上次计数", async () => {
    renderPage({ data: { ...overview, roots: [{ ...root, health: "needs_review", reason: "mass_disappearance", isFresh: false, latestScan: { ...scan, status: "rejected", reason: "mass_disappearance" } }] } });
    expect(await screen.findByText("目录待复核")).toBeTruthy();
    expect(screen.getByText("索引已过期")).toBeTruthy();
    expect(screen.getByText("上次盘点存在", { selector: "span" })).toHaveTextContent("2956");
    expect(screen.getAllByText("大量文件消失，保留上次索引").length).toBeGreaterThan(0);
  });
  it("交付登记单独标识，不能读作完整目录扫描", async () => {
    const delivery = { ...scan, id: "delivery-1", status: "delivery" };
    renderPage({ data: { ...overview, roots: [{ ...root, latestScan: delivery }] }, scans: [delivery] });
    fireEvent.click(await screen.findByRole("button", { name: "扫描历史" }));
    expect(await screen.findByRole("option", { name: /交付登记/ })).toBeTruthy();
    expect(screen.getByText("交付登记：只记录已交付资产，非完整目录扫描。")).toBeTruthy();
  });
  it("本地修改与冲突使用现有扫描操作核对，不增加请求入口", async () => {
    const calls = renderPage({ data: { ...overview, roots: [{ ...root, localChanges: {
      pendingCount: 2, recentConflicts: [{ id: "mutation-1", relativePath: "电影/待核对.strm", operation: "write", errorCode: "local_mutation_conflict", updatedAt: scan.finishedAt }],
    } }] } });
    expect(await screen.findByText(/本地修改待核对：2 项/)).toBeTruthy();
    expect(screen.getByText(/最近的本地修改有冲突记录/)).toBeTruthy();
    expect(screen.getByText(/电影\/待核对.strm/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "扫描目录" }));
    await waitFor(() => expect(calls.some((call) => call.path.endsWith("/root-1/scan") && call.method === "POST")).toBe(true));
    expect(calls.some((call) => /mutations|provenance/.test(call.path))).toBe(false);
  });
  it("真实交付、人工导入与扫描证据分别展示，未提供证据时不编造历史", async () => {
    renderPage({ provenance: [
      { kind: "subscription_delivery", recordId: "receipt-1", taskId: "task/1", observedAt: scan.finishedAt },
      { kind: "manual_import", recordId: "mutation-1", jobId: "import#1", observedAt: scan.finishedAt },
      { kind: "local_scan", recordId: "scan-evidence-1", observedAt: scan.finishedAt },
    ] });
    expect(await screen.findByText(/订阅交付凭据/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "查看交付任务" })).toHaveAttribute("href", "/jobs/media:task%2F1");
    expect(screen.getByRole("link", { name: "查看导入作业" })).toHaveAttribute("href", "/jobs/job:import%231");
    expect(screen.getByText(/本地扫描证据/)).toBeTruthy();
  });
  it("读取失败可见，不伪装成空索引", async () => {
    renderPage({ fail: "索引暂时无法读取" });
    expect(await screen.findByText("索引暂时无法读取")).toBeTruthy();
    expect(screen.queryByText("没有符合条件的文件")).toBeNull();
  });
});

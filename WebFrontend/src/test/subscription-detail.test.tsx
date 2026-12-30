import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SubscriptionDetailPage } from "../features/subscriptions/pages/SubscriptionDetailPage";

function response(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const detail = {
  id: "sub-1",
  title: "将夜 第二季",
  tmdbId: 79008,
  kind: "tv",
  enabled: true,
  episodes: [
    { season: 2, episode: 5, status: "completed", taskId: "task-5" },
    { season: 2, episode: 6, status: "awaiting_selection", taskId: "task-6", canSelectCandidate: true },
    { season: 2, episode: 7, status: "not_aired", taskId: "task-7" },
  ],
};

vi.mock("../features/auth/AuthContext", async importOriginal => ({...await importOriginal<typeof import("../features/auth/AuthContext")>(), useFileReviewSession:()=>"a".repeat(64)}));
function renderPage(entry: string) {
  localStorage.clear();
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/subscriptions/:subscriptionId" element={<SubscriptionDetailPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function openSubscriptionSettings() {
  const panel = (await screen.findByText("订阅设置与资源状态")).closest("details")!;
  panel.open = true;
  fireEvent(panel, new Event("toggle"));
}

/** 剧集映射收进了更多菜单，看它得先点开。 */
async function openMapping() {
  fireEvent.click(await screen.findByRole("button", { name: "更多操作" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "剧集映射" }));
}

describe("订阅详情的分集定位", () => {
  // Vitest runs without `globals`, so React Testing Library never registers its
  // own auto-cleanup: without this the previous test's markup stays in the
  // document and queries match it instead of the fresh render.
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("区分首次核对完成与当前缺集，不把缺集写成已交付", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response({ ...detail, inventoryState: "current",
      initialReconcileState: "succeeded", expectedCount: 12, presentCount: 9, missingCount: 3 })));
    renderPage("/subscriptions/sub-1");
    const counts=(await screen.findByText("已确认播出")).closest("dl");
    expect(counts).toHaveTextContent("已入库9 集");
    expect(counts).toHaveTextContent("缺少3 集");
    expect(counts).toHaveTextContent("已确认播出12 集");
    expect(screen.queryByRole("region",{name:"首次核对"})).not.toBeInTheDocument();
  });

  it("从已归档进入的订阅详情返回到已归档并保留搜索词", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response({ ...detail, archivedAt: "2026-01-01T00:00:00" })));
    renderPage("/subscriptions/sub-1?q=%E5%BD%92%E6%A1%A3%E9%AA%8C%E6%94%B6&fromArchived=1");
    const back = await screen.findByRole("link", { name: "返回已归档" });
    expect(back).toHaveAttribute("href", "/subscriptions/archived?q=%E5%BD%92%E6%A1%A3%E9%AA%8C%E6%94%B6");
  });

  it("交付暂停的分集显示当前原因和任务入口，归入需要处理", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response({ ...detail, episodes: [{
      season: 1, episode: 195, status: "transferring", functionLabel: "转存", taskId: "task-195",
      deliveryHeld: true, deliveryHoldReason: "目录绑定已变，待核对", canRetry: true,
      failure: { code: "file_not_matched", message: "未匹配到本集视频，请核对文件或换源。" },
    }] })));
    renderPage("/subscriptions/sub-1");

    const card = (await screen.findByText("S01E195")).closest<HTMLElement>(".episode")!;
    expect(within(card).getByText("交付暂停")).toHaveClass("status-warning");
    expect(within(card).getByText("目录绑定已变，待核对")).toBeVisible();
    expect(within(card).getByRole("link", { name: "查看任务" })).toHaveAttribute("href", "/jobs/media%3Atask-195");
    expect(within(card).queryByText("转存中")).toBeNull();
    expect(within(card).queryByText(/未匹配到本集视频/)).toBeNull();
    expect(within(card).queryByRole("button", { name: "重试" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "进行中" }));
    expect(screen.queryByText("S01E195")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "需要处理" }));
    expect(screen.getByText("S01E195")).toBeVisible();
  });

  it("按任务链接带来的 episode 参数高亮并滚动到该集", async () => {
    // jsdom has no layout, so scrollIntoView is not defined on Element.
    const scrollIntoView = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async () => response(detail)));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    });

    const { container } = renderPage("/subscriptions/sub-1?episode=2x6");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    const focused = container.querySelectorAll(".episode.is-focused");
    expect(focused).toHaveLength(1);
    expect(focused[0].getAttribute("data-episode")).toBe("2x6");
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("没有 episode 参数时不高亮也不滚动", async () => {
    const scrollIntoView = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async () => response(detail)));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    });

    const { container } = renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    expect(container.querySelectorAll(".episode.is-focused")).toHaveLength(0);
    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it("在已定位的分集上点选源不再重复滚动", async () => {
    const scrollIntoView = vi.fn();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/candidates")) return response([]);
      return response(detail);
    }));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    });

    renderPage("/subscriptions/sub-1?episode=2x6&task=task-6&action=candidates");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    expect(await screen.findByRole("dialog", { name: "为 S02E06 选择资源" })).toBeInTheDocument();
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("关闭候选弹窗后保留分集定位", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/candidates")) return response([]);
      return response(detail);
    }));
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: vi.fn(),
      configurable: true,
      writable: true,
    });

    const { container } = renderPage("/subscriptions/sub-1?episode=2x6&task=task-6&action=candidates");

    expect(await screen.findByRole("dialog", { name: "为 S02E06 选择资源" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(container.querySelectorAll(".episode.is-focused")).toHaveLength(1);
  });

  it("候选为空时仍可从资源库刷新", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/candidates")) return response([]);
      return response(detail);
    });
    vi.stubGlobal("fetch", fetchMock);
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: vi.fn(),
      configurable: true,
      writable: true,
    });

    renderPage("/subscriptions/sub-1?episode=2x6&task=task-6&action=candidates");

    // 空列表恰恰是最需要刷新的时候，所以这个按钮不跟着「检测链接有效性」一起隐藏。
    expect(await screen.findByText("暂无候选资源")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "检测链接有效性" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "从资源库刷新" }));

    await screen.findByText("候选已刷新");
    const refresh = fetchMock.mock.calls.find(([input]) => String(input).includes("/candidates/refresh"));
    expect(refresh?.[0]).toContain("/api/v1/tasks/task-6/candidates/refresh");
  });

  it("等资源时分集只链接任务，不执行写操作", async () => {
    const waiting = {
      ...detail,
      episodes: [
        { season: 2, episode: 8, status: "waiting_resource", taskId: "task-8", canResearch: true },
      ],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/candidates/refresh")) return response({ candidateCount: 0 });
      return response(waiting);
    });
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S02E08")).toBeInTheDocument();
    const card = within(screen.getByText("S02E08").closest(".episode") as HTMLElement);
    expect(card.queryByRole("button")).not.toBeInTheDocument();
    expect(card.getByRole("link", { name: "查看任务" })).toHaveAttribute("href", "/jobs/media%3Atask-8");
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/candidates/refresh"))).toBe(false);
  });

  it("对不上文件的那一集可以指认包里的文件", async () => {
    const blocked = {
      ...detail,
      episodes: [{
        season: 2, episode: 9, status: "failed", taskId: "task-9",
        canRetry: true, canConfirmFile: true,
      }],
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/transfer-files")) {
        return response({ recovery: {
          taskVersion: "task-v1", transferVersion: "transfer-v1", status: "ready",
          reason: "可复用原转存文件；恢复前会重新核对文件", suggestedFileId: "f2",
        }, files: [
          { fileId: "f2", name: "一念永恒.S03E02.mkv", size: 900 },
          { fileId: "f1", name: "一念永恒.S03E01.mkv", size: 300 },
        ] });
      }
      if (String(input).endsWith("/confirm-file")) return response({id:"task-9",state:"pending_organize"});
      if (String(input).endsWith("/auth/session")) return response({authenticated:true,fileReviewScope:"a".repeat(64)});
      if (decodeURIComponent(String(input)).includes("/api/v1/jobs/media:")) {
        const id = decodeURIComponent(String(input)).split("media:")[1];
        return response({id:"media:"+id,domainTaskId:id,kind:"media_pipeline",subscriptionId:"sub-1",season:2,episode:9,
          relatedTasks:id==="task-new"?[{id:"media:task-9",type:"media_pipeline",relation:"original_transfer"}]:[]});
      }

      return response(blocked);
    });
    vi.stubGlobal("fetch", fetchMock);
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      value: vi.fn(), configurable: true, writable: true,
    });

    renderPage("/subscriptions/sub-1?episode=2x9&task=task-9&action=files");
    expect(await screen.findByRole("dialog", { name: "S02E09 · 原转存文件" })).toBeInTheDocument();
    expect(await screen.findByText("一念永恒.S03E02.mkv")).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: "确认用于本集" })[0]);
    await screen.findByText("文件已确认，整理中");
    const confirmed = fetchMock.mock.calls.find(([input]) => String(input).includes("/confirm-file"));
    expect(confirmed?.[0]).toContain("/api/v1/tasks/task-9/confirm-file");
    expect(JSON.parse(String(confirmed?.[1]?.body))).toEqual({ fileId: "f2", taskVersion: "task-v1", transferVersion: "transfer-v1" });
  });

  it("跨季编号冲突时保留原文件名，停止指认和换源", async () => {
    const blocked = { ...detail, episodes: [{
      season: 1, episode: 9, status: "failed", taskId: "task-9", canConfirmFile: true,
    }] };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/transfer-files")) return response({
        files: [{ fileId: "f1", name: "一念永恒.S02E09.mkv", size: 900 }],
        recovery: { status: "blocked", reason: "请先核对剧集映射", reasonCode: "cross_season_numbering" },
      });
      return response(blocked);
    }));
    renderPage("/subscriptions/sub-1?episode=1x9&task=task-9&action=files");
    expect(await screen.findByText("请先核对剧集映射")).toBeInTheDocument();
    expect(screen.getByText("一念永恒.S02E09.mkv")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认用于本集" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "换源补集" })).not.toBeInTheDocument();
  });

  it.each([false, true])("只允许显式选择已确认合集，明确区分是否只复用：%s", async (canReuse) => {
    const blocked = { ...detail, episodes: [{
      season: 1, episode: 9, status: "failed", taskId: "task-9", canConfirmFile: true,
    }] };
    const mock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).endsWith("/transfer-files")) return response({
        files: [{ fileId: "f1", name: "示例.S02E09.mkv", size: 900 }],
        recovery: {
          status: "blocked", reason: "请先核对剧集映射", reasonCode: "cross_season_numbering",
          taskVersion: "task-v1", transferVersion: "transfer-v1",
          confirmedPacks: [{ resourceId: "pack-1", title: "示例 [01-22 Fin]", canReuse }],
        },
      });
      if (String(input).endsWith("/replace-source")) return response({ id: "task-new", state: "pending_search" });
      if (String(input).endsWith("/auth/session")) return response({authenticated:true,fileReviewScope:"a".repeat(64)});
      if (decodeURIComponent(String(input)).includes("/api/v1/jobs/media:")) {
        const id = decodeURIComponent(String(input)).split("media:")[1];
        return response({id:"media:"+id,domainTaskId:id,kind:"media_pipeline",subscriptionId:"sub-1",season:1,episode:9,
          relatedTasks:id==="task-new"?[{id:"media:task-9",type:"media_pipeline",relation:"original_transfer"}]:[]});
      }

      return response(blocked);
    });
    vi.stubGlobal("fetch", mock);
    renderPage("/subscriptions/sub-1?episode=1x9&task=task-9&action=files");
    expect(await screen.findByRole("button", { name: "选择合集后继续" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "确认用于本集" })).not.toBeInTheDocument();
    expect(mock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
    fireEvent.change(screen.getByRole("combobox", { name: "已确认连续编号的合集" }), { target: { value: "pack-1" } });
    const submit = screen.getByRole("button", { name: canReuse ? "复用已有转存" : "新转存补本集" });
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    expect(await screen.findByText(canReuse ? "已排队复用已有转存" : "已排队用所选合集补本集")).toBeVisible();
    const writes = mock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(writes).toHaveLength(1);
    expect(writes[0]?.[0]).toBe("/api/v1/tasks/task-9/replace-source");
    expect(JSON.parse(String(writes[0]?.[1]?.body))).toEqual({
      taskVersion: "task-v1", transferVersion: "transfer-v1", confirmedPackResourceId: "pack-1", reuseOnly: canReuse,
    });
  });

  it.each([false, true])("核对成功后仍显示回执和跨季冲突（首次刷新失败：%s）", async (refreshFails) => {
    const subscription = { ...detail, episodes: [{
      season: 1, episode: 47, status: "failed", taskId: "task-47", canConfirmFile: true,
    }] };
    const incomplete = { files: [], recovery: {
      reasonCode: "manifest_truncated", reason: "原转存文件清单不完整",
      canRecheckFiles: true, taskVersion: "task-v1", transferVersion: "transfer-v1",
    } };
    const conflict = { files: [{ fileId: "f1", name: "示例.S02E17.mkv", size: 900 }], recovery: {
      status: "blocked", reasonCode: "cross_season_numbering", reason: "请先核对剧集映射",
    } };
    let reads = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/recheck-transfer-files")) return new Response(null, { status: 204 });
      if (url.endsWith("/transfer-files")) {
        reads += 1;
        if (reads === 1) return response(incomplete);
        if (refreshFails && reads === 2) return response({ detail: "暂时读取不到文件清单" }, 503);
        return response(conflict);
      }
      return response(subscription);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage("/subscriptions/sub-1?episode=1x47&task=task-47&action=files");
    fireEvent.click(await screen.findByRole("button", { name: "从 115 核对文件" }));

    if (refreshFails) {
      expect(await screen.findByText(/清单已保存，但读取失败/)).toBeVisible();
      expect(screen.getByRole("alert")).toHaveTextContent("暂时读取不到文件清单");
      expect(screen.queryByRole("button", { name: "从 115 核对文件" })).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "刷新清单" }));
    }
    expect(await screen.findByText("已保存原下载清单")).toBeVisible();
    expect(screen.getByText("请先核对剧集映射")).toBeVisible();
    expect(screen.getByText("示例.S02E17.mkv")).toBeVisible();
    expect(screen.queryByRole("button", { name: "确认用于本集" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "换源补集" })).not.toBeInTheDocument();
    const writes = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(writes).toHaveLength(1);
    expect(writes[0]?.[0]).toBe("/api/v1/tasks/task-47/recheck-transfer-files");
    expect(JSON.parse(String(writes[0]?.[1]?.body))).toEqual({ taskVersion: "task-v1", transferVersion: "transfer-v1" });
  });

  it("115 未确认原下载时显示具体原因，不出现保存成功或换源", async () => {
    const subscription = { ...detail, episodes: [{
      season: 1, episode: 47, status: "failed", taskId: "task-47", canConfirmFile: true,
    }] };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/recheck-transfer-files")) {
        return response({ detail: "115 原下载尚未确认完成，请先核对原下载" }, 409);
      }
      if (url.endsWith("/transfer-files")) return response({ files: [], recovery: {
        reasonCode: "manifest_truncated", reason: "原转存文件清单不完整",
        canRecheckFiles: true, taskVersion: "task-v1", transferVersion: "transfer-v1",
      } });
      return response(subscription);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage("/subscriptions/sub-1?episode=1x47&task=task-47&action=files");
    fireEvent.click(await screen.findByRole("button", { name: "从 115 核对文件" }));
    expect(await screen.findByText("115 原下载尚未确认完成，请先核对原下载")).toBeVisible();
    expect(screen.queryByRole("button", { name: "刷新清单" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "换源补集" })).not.toBeInTheDocument();
    expect(screen.queryByText("已保存原下载清单")).not.toBeInTheDocument();
  });

  it.each([false, true])("原下载核查非成功后读取已保存结论（读取出错：%s）", async (readFails) => {
    const subscription = { ...detail, episodes: [{
      season: 1, episode: 47, status: "failed", taskId: "task-47", canConfirmFile: true,
    }] };
    let reads = 0;
    const recovery = {
      reasonCode: "manifest_truncated", reason: "原转存文件清单不完整",
      canRecheckFiles: true, taskVersion: "task-v1", transferVersion: "transfer-v1",
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/recheck-transfer-files")) return response({ detail: "原下载未确认" }, 409);
      if (url.endsWith("/transfer-files")) {
        reads += 1;
        if (reads === 1) return response({ files: [], recovery });
        if (reads === 2 && readFails) return response({ detail: "读取核查结果失败" }, 503);
        return response({ files: [], recovery: { ...recovery, fileCheckOutcome: {
          status: "unknown", reason: "115 没有返回唯一的原下载记录",
          attempts: 1, finished: true, checkedAt: "2026-12-15T13:00:00Z",
        } } });
      }
      return response(subscription);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage("/subscriptions/sub-1?episode=1x47&task=task-47&action=files");
    fireEvent.click(await screen.findByRole("button", { name: "从 115 核对文件" }));
    if (readFails) {
      expect(await screen.findByText(/暂时读不到最新结果/)).toBeVisible();
      expect(screen.queryByRole("button", { name: "从 115 核对文件" })).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "刷新清单" }));
    }
    expect(await screen.findByText(/自动核查已停止，可手动重查。115 没有返回唯一的原下载记录/)).toBeVisible();
    expect(screen.getByText("未能确认原下载文件")).toBeVisible();
    expect(screen.queryByText("文件清单待核对")).not.toBeInTheDocument();
    expect(screen.queryByText("已保存原下载清单")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "换源补集" })).not.toBeInTheDocument();
    const writes = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(writes.map(([url]) => url)).toEqual(["/api/v1/tasks/task-47/recheck-transfer-files"]);
    expect(reads).toBe(readFails ? 3 : 2);
  });

  it("库存已有原文件时核验收编，携带资产版本且不再整理", async () => {
    const existing = { ...detail, episodes: [{season: 2, episode: 9, status: "failed", taskId: "task-9", canConfirmFile: true}] };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/transfer-files")) return response({files: [], recovery: {
        status: "adopt_existing", reason: "库存已有对应文件", taskVersion: "task-v1", transferVersion: "transfer-v1",
        suggestedFileId: "original-file", localAssetId: "asset-original", localAssetVersionId: "version-original",
      }});
      if (String(input).endsWith("/adopt-existing")) return response({id:"task-9",state:"adopted"});
      if (String(input).endsWith("/auth/session")) return response({authenticated:true,fileReviewScope:"a".repeat(64)});
      if (decodeURIComponent(String(input)).includes("/api/v1/jobs/media:")) {
        const id = decodeURIComponent(String(input)).split("media:")[1];
        return response({id:"media:"+id,domainTaskId:id,kind:"media_pipeline",subscriptionId:"sub-1",season:2,episode:9,
          relatedTasks:id==="task-new"?[{id:"media:task-9",type:"media_pipeline",relation:"original_transfer"}]:[]});
      }

      return response(existing);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage("/subscriptions/sub-1?episode=2x9&task=task-9&action=files");
    fireEvent.click(await screen.findByRole("button", { name: "核验并使用已有文件" }));
    await screen.findByText("已核验并使用已有文件");
    const adopted = fetchMock.mock.calls.find(([input]) => String(input).includes("/adopt-existing"));
    expect(JSON.parse(String(adopted?.[1]?.body))).toEqual({fileId: "original-file", taskVersion: "task-v1", transferVersion: "transfer-v1", assetId: "asset-original", assetVersionId: "version-original"});
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/confirm-file"))).toBe(false);
  });

  it("原转存缺少本集时可以带着原任务版本逐集换源", async () => {
    const mismatch = { ...detail, episodes: [{
      season: 2, episode: 9, status: "failed", taskId: "task-9", canConfirmFile: true,
    }] };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).includes("/transfer-files")) return response({
        files: [{fileId: "other", name: "S02E08.mkv", size: 123}], recovery: {
          status: "blocked", reasonCode: "no_matching_file", reason: "未收到本集", confirmableFileIds: [],
          canReplaceSource: true, taskVersion: "task-v1", transferVersion: "transfer-v1" },
      });
      if (String(input).includes("/replace-source")) return response({ id: "task-new", state: "pending_search" });
      if (String(input).endsWith("/auth/session")) return response({authenticated:true,fileReviewScope:"a".repeat(64)});
      if (decodeURIComponent(String(input)).includes("/api/v1/jobs/media:")) {
        const id = decodeURIComponent(String(input)).split("media:")[1];
        return response({id:"media:"+id,domainTaskId:id,kind:"media_pipeline",subscriptionId:"sub-1",season:2,episode:9,
          relatedTasks:id==="task-new"?[{id:"media:task-9",type:"media_pipeline",relation:"original_transfer"}]:[]});
      }

      return response(mismatch);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage("/subscriptions/sub-1?episode=2x9&task=task-9&action=files");
    await screen.findByText("原转存文件不含本集");
    expect(screen.getByText("查看原文件（1）")).toBeVisible();
    expect(screen.queryByRole("button", { name: "确认用于本集" })).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "换源补集" }));
    await screen.findByText("已排队重新找源");
    const submitted = fetchMock.mock.calls.find(([input]) => String(input).endsWith("/tasks/task-9/replace-source"));
    expect(JSON.parse(String(submitted?.[1]?.body))).toEqual({ taskVersion: "task-v1", transferVersion: "transfer-v1" });
  });

  it("超时任务只能核对原目录，不会因此重新提交转存", async () => {
    const pending = { ...detail, episodes: [{
      season: 2, episode: 9, status: "failed", taskId: "task-9", canRetry: false,
      canConfirmFile: false, failure: { code: "transfer_timeout", message: "原下载结果待核实" },
    }] };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/transfer-files?verify=true")) return response({
        files: [], recovery: { status: "reconcile", reason: "核对原结果" },
        remoteCheck: { directoryCount: 2, fileCount: 3, reason: "原远端提交结果仍需核实", providerSubmissionConfirmed: false },
      });
      return response(pending);
    });
    vi.stubGlobal("fetch", fetchMock);
    renderPage("/subscriptions/sub-1?episode=2x9&task=task-9&action=check-transfer");
    fireEvent.click(await screen.findByRole("button",{name:"查询 115 目录"}));
    expect(await screen.findByText("原远端提交结果仍需核实")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认用于本集" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "换源补集" })).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/confirm-file"))).toBe(false);
  });

  it.each(["original_account_unproven", "exact_reader_unavailable", "unsupported", "unexpected_capability", "missing_reason"])("旧下载书签只读本地记录，不以目录核对替代：%s", async (reasonCode) => {
    const pending = { ...detail, episodes: [{season: 2, episode: 9, taskId: "task-9",
      failure: {code:"identity_prior_acquisition_requires_reconciliation"}}]};
    const requests:string[]=[];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      requests.push((init?.method || "GET")+" "+input);
      if(String(input).endsWith("/prior-file-preflight")) return reasonCode==="unsupported"
        ? response({detail:"Not found"},404) : reasonCode==="unexpected_capability"
        ? response({localCandidate:true,canImport:true,reasonCode:"original_account_unproven",reason:""})
        : reasonCode==="missing_reason" ? response({localCandidate:true,canImport:false,reasonCode:"original_account_unproven"})
        : response({localCandidate:true,canImport:false,reasonCode,reason:""});
      return response(pending);
    }));
    renderPage("/subscriptions/sub-1?episode=2x9&task=task-9&action=check-transfer");
    await screen.findByText(["unsupported","unexpected_capability","missing_reason"].includes(reasonCode) ? /暂时无法读取旧文件记录/ :
      reasonCode === "original_account_unproven" ? /无法确认原下载账号/ : /暂不能只核验这个文件/);
    expect(requests.some(url=>url.includes("/transfer-files") || !url.startsWith("GET "))).toBe(false);
    expect(screen.queryByRole("button",{name:/查询 115|确认复用|提交入库/})).toBeNull();
  });

  it("订阅设置和映射入口读取同一作品身份", async () => {
    const work = { seriesId: "show", requestedTmdbId: 79008, primaryTmdbId: 79008, revision: 1,
      commandsEnabled: true, members: [], associations: [] };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) =>
      response(String(input).includes("/episode-identities/") ? work : detail));
    vi.stubGlobal("fetch", fetchMock);
    renderPage("/subscriptions/sub-1");
    await openSubscriptionSettings();
    expect(await screen.findByText("主 TMDB 79008")).toBeInTheDocument();
    await openMapping();
    expect(await screen.findByText("整理使用主 TMDB 79008 的原生编号")).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("season-aliases"))).toBe(false);
  });

  it("页头收起归档，确认后才发出删除请求", async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => response(detail));
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("S02E06")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "归档" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "更多操作" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "归档" }));

    // 菜单项只是把问题摆到页面上，请求要等确认按钮。
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);
    fireEvent.click(await screen.findByRole("button", { name: "归档" }));

    await screen.findByText("已归档");
    const archive = fetchMock.mock.calls.find(([, init]) => init?.method === "DELETE");
    expect(archive?.[0]).toContain("/api/v1/subscriptions/sub-1");
  });
  it("电影没有季号，这一整块都不出现", async () => {
    const movie = { ...detail, kind: "movie", episodes: [] };
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => response(movie));
    vi.stubGlobal("fetch", fetchMock);

    renderPage("/subscriptions/sub-1");

    expect(await screen.findByText("高级选源偏好")).toBeInTheDocument();
    expect(screen.queryByText("剧集映射")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "更多操作" }));
    expect(await screen.findByRole("menuitem", { name: "归档" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "剧集映射" })).toBeNull();
  });
});

it("排期、处理状态和库存分别显示，未知排期不显示为等待资源", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => response({
    ...detail,
    episodes: [
      { season: 1, episode: 100, status: "not_aired", airDate: "2099-01-01", airState: "scheduled", airEvidence: "tmdb_schedule", inventoryState: "missing", pipelineState: "waiting_resource", aliases: [], canResearch: false, canRetry: false, canSelectCandidate: false },
      { season: 1, episode: 101, status: "air_date_unknown", airDate: null, airState: "unknown", inventoryState: "missing", pipelineState: "waiting_resource", aliases: [], canResearch: false, canRetry: false, canSelectCandidate: false },
    ],
  })));
  try {
    renderPage("/subscriptions/sub-1?ep=all");
    expect(await screen.findByText("S01E100")).toBeInTheDocument();
    expect(within(document.querySelector('[data-episode="1x100"]') as HTMLElement).getByText("待播出")).toBeInTheDocument();
    expect(screen.getByText("排期待确认")).toBeInTheDocument();
    expect(screen.getByText("计划播出：2099-01-01")).toBeInTheDocument();
    expect(screen.queryByText("S02E100")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重新匹配" })).not.toBeInTheDocument();
  } finally {
    cleanup();
    vi.unstubAllGlobals();
  }
});

it("普通等待的分集只显示库存、补搜原因和时间，保留真实失败和进行中结果", async () => {
  const ep = {season:1, episode:1, status:"waiting_resource", pipelineState:"waiting_resource", aired:true,
    airState:"due", inventoryState:"missing", taskId:"wait-test", functionLabel:"检索",
    resourceWait:{reason:"no_verified_resource", nextSearchAt:"2026-12-25T00:42:00Z"},
    episodeWork:{kind:"search", state:"succeeded", result:"本轮未找到资源"}};
  vi.stubGlobal("fetch", vi.fn(async () => response({...detail, episodes:[ep,
    {...ep, episode:2, taskId:"running", episodeWork:{kind:"search",state:"running"}},
    {...ep, episode:3, taskId:"failed-search", episodeWork:{kind:"search",state:"failed",result:"本轮检索失败"}}]})));
  try {
    renderPage("/subscriptions/sub-1?ep=all");
    await screen.findByText("S01E01");
    const row = within(document.querySelector('[data-episode="1x1"]') as HTMLElement);
    expect(row.getByText("缺集")).toBeVisible();
    expect(row.getByText(/暂无已核对资源.*下次补搜计划/)).toBeVisible();
    expect(row.queryByText(/本轮未找到资源|等待资源|^检索$/)).not.toBeInTheDocument();
    expect(row.getByRole("link",{name:"查看任务"})).toBeVisible();
    expect(within(document.querySelector('[data-episode="1x2"]') as HTMLElement).getByRole("status")).toHaveTextContent("正在查找资源");
    expect(within(document.querySelector('[data-episode="1x3"]') as HTMLElement).getByRole("status")).toHaveTextContent("本轮检索失败");
  } finally { cleanup(); vi.unstubAllGlobals(); }
});

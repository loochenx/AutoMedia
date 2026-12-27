import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AuthProvider, useAuth } from "../features/auth/AuthContext";
import { decisionOrigin } from "../features/jobs/decisionInbox";
import { PackFillDialog } from "../features/subscriptions/components/packParts";
import { SystemUpdatesPage } from "../features/system/pages/SystemUpdatesPage";
import { UpgradeRunDetail } from "../features/upgrades/components/UpgradeRunDetail";
import { WashDecisionPage } from "../features/upgrades/workspace/WashDecisionPage";
import WashWorkspacePage from "../features/upgrades/workspace/WashWorkspacePage";
import { assetScanLabels } from "../uiLabels";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  localStorage.clear();
  sessionStorage.clear();
});

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="loc">{loc.pathname + loc.search}</div>;
}

describe("v6.6.4 frontend audit regressions", () => {
  it("#35 assetScanLabels includes failed and cancelled", () => {
    expect(assetScanLabels.failed).toBe("扫描失败");
    expect(assetScanLabels.cancelled).toBe("已取消");
  });

  it("#15 decisionOrigin accepts encoded/colon mediaId for wash return links", () => {
    expect(decisionOrigin("/library/tv%3A123/wash?season=1&view=history")).toBe(
      "/library/tv%3A123/wash?season=1&view=history",
    );
    expect(decisionOrigin("/library/tv:456/wash?ep=S01E02")).toBe(
      "/library/tv:456/wash?ep=S01E02",
    );
  });

  it("#15 WashDecisionPage decodes percent-encoded mediaId before querying library item", async () => {
    const requested: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        requested.push(url);
        if (url.includes("/api/v1/library/")) {
          return Response.json({ id: "tv:123", tmdbId: 123, kind: "tv", title: "测试剧" });
        }
        if (url.includes("/decision")) {
          return Response.json({
            id: "mem-1",
            batchId: "batch-1",
            memberId: "mem-1",
            kind: "tv",
            tmdbId: 123,
            title: "洗版",
            episodeKey: "S01E01",
            requestedGoal: "4k_hdr10_hevc",
            originalLabel: "1080p SDR",
            actualLabel: "4K SDR",
            state: "review",
            expiresAt: new Date(Date.now() + 60_000).toISOString(),
            canAccept: true,
            canKeep: true,
          });
        }
        return Response.json({ items: [] });
      }),
    );

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter
          initialEntries={[
            "/jobs/decisions/mem-1?batch=batch-1&returnTo=" +
              encodeURIComponent("/library/tv%3A123/wash?season=1"),
          ]}
        >
          <Routes>
            <Route path="/jobs/decisions/:id" element={<WashDecisionPage id="wash:mem-1" />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(requested.some(url => url.endsWith("/api/v1/library/tv%3A123"))).toBe(true),
    );
    expect(requested.some(url => url.includes("%253A"))).toBe(false);
  });

  it("#12 SystemUpdatesPage omits planToken for multi-service updates", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/run") && init?.method === "POST") {
        return Response.json({ requestId: "10000000-0000-0000-0000-000000000099" }, { status: 202 });
      }
      return Response.json({
        available: true,
        checkedAt: new Date().toISOString(),
        planToken: "tok-abc",
        components: [
          {
            id: "pansou",
            name: "PanSou",
            currentVersion: "1.0.0",
            latestVersion: "1.0.1",
            updateAvailable: true,
            canUpdate: true,
          },
          {
            id: "automedia",
            name: "AutoMedia",
            currentVersion: "6.6.3",
            latestVersion: "6.6.4",
            updateAvailable: true,
            canUpdate: true,
          },
        ],
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <SystemUpdatesPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const btn = await screen.findByRole("button", { name: "安装组件更新" });
    await waitFor(() => expect(btn).toBeEnabled());
    fireEvent.click(btn);
    await waitFor(() =>
      expect(fetchMock.mock.calls.some(([u]) => String(u).endsWith("/run"))).toBe(true),
    );
    const call = fetchMock.mock.calls.find(([u]) => String(u).endsWith("/run"));
    const body = JSON.parse(String(call?.[1]?.body));
    expect(body.services).toEqual(["pansou", "automedia"]);
    expect(body.planToken).toBeUndefined();
  });

  it("#16 UpgradeRunDetail resets autoAcquire and autoReplace on candidate re-preview", () => {
    const onSend = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <UpgradeRunDetail
            run="run-1"
            item=""
            hasTarget={false}
            canonical={false}
            params={new URLSearchParams()}
            busy={false}
            isAcquiring={false}
            acquisitionBlocked={false}
            selection={[]}
            confirmed={[]}
            setSelection={vi.fn()}
            onSend={onSend}
            onSubmitAcquisition={vi.fn()}
            confirmation={{ ask: vi.fn(), element: null }}
            result={{
              id: "run-1",
              state: "preview",
              version: 1,
              rule_id: null,
              policy: {
                kind: "tv",
                tmdbId: 100,
                resolution: 2160,
                autoAcquire: true,
                autoReplace: true,
              },
              items: [
                {
                  id: "item-1",
                  asset_id: "asset-1",
                  path: "/media/Show/S01E01.strm",
                  state: "search",
                  reason: "upgrade",
                  options: [],
                  acquisitions: [{ id: "acq-1", state: "candidate", fileName: "Show.mkv" }],
                },
              ],
            } as unknown as Parameters<typeof UpgradeRunDetail>[0]["result"]}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "重新预览这个版本" }));
    expect(onSend).toHaveBeenCalledWith(
      "upgrade-runs",
      expect.objectContaining({
        policy: expect.objectContaining({ autoAcquire: false, autoReplace: false }),
      }),
    );
  });

  it("#30 AuthContext ignores stale /session response resolved after login", async () => {
    let resolveSession!: (res: Response) => void;
    const sessionPromise = new Promise<Response>(resolve => {
      resolveSession = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/v1/auth/session")) return sessionPromise;
        if (url.endsWith("/api/v1/auth/login")) {
          return Promise.resolve(Response.json({ csrfToken: "fresh-csrf" }));
        }
        return Promise.resolve(Response.json({}));
      }),
    );

    function Harness() {
      const auth = useAuth();
      return (
        <div>
          <span data-testid="state">
            {auth.authenticated ? "authed" : auth.reconnecting ? "reconnecting" : "guest"}
          </span>
          <button
            type="button"
            onClick={() => void auth.login("admin", "secret123456", false)}
          >
            login
          </button>
        </div>
      );
    }

    const qc = new QueryClient();
    render(
      <QueryClientProvider client={qc}>
        <AuthProvider>
          <Harness />
        </AuthProvider>
      </QueryClientProvider>,
    );

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "login" }));
    });
    expect(screen.getByTestId("state")).toHaveTextContent("authed");

    await act(async () => {
      resolveSession(Response.json({ authenticated: false, csrfToken: null }));
    });
    expect(screen.getByTestId("state")).toHaveTextContent("authed");
  });

  it("#30 PackFillDialog clears packOp and re-enables button if refetch fails", async () => {
    let scanCalls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/pack/scan/scan-1")) {
          scanCalls += 1;
          if (scanCalls >= 2) return new Response("boom", { status: 500 });
          return Response.json({
            jobId: "scan-1",
            state: "succeeded",
            preview: {
              url: "https://115.com/s/pack",
              subscriptionId: "sub-1",
              wantedCount: 2,
              matchedCount: 1,
              seasonUnknownCount: 0,
              fileCount: 1,
              directoriesVisited: 1,
              rows: [
                {
                  taskId: "task-1",
                  season: 1,
                  episode: 1,
                  status: "matched",
                  fileId: "f1",
                  fileName: "S01E01.mkv",
                  selected: true,
                  options: [{ fileId: "f1", name: "S01E01.mkv", size: 1000, path: "S01E01.mkv" }],
                },
              ],
            },
          });
        }
        if (url.includes("/pack/commit") && init?.method === "POST") {
          return Response.json({ transferId: "tr-1", episodeCount: 1 });
        }
        return Response.json({});
      }),
    );

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/subscriptions/sub-1?scan=scan-1"]}>
          <PackFillDialog
            subscriptionId="sub-1"
            scanId="scan-1"
            onClose={vi.fn()}
            onDone={async () => {}}
          />
          <LocationProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const commitBtn = await screen.findByRole("button", { name: /转存选中的 1 集/ });
    fireEvent.click(commitBtn);

    await waitFor(() => {
      expect(screen.getByTestId("loc").textContent).not.toContain("packOp=");
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("请求失败（500）");
    expect(scanCalls).toBe(2);
  });

  it("#30 WashWorkspacePage excludes out-of-scope focus batch from history", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/v1/library/tv-4")) {
          return Response.json({
            id: "tv-4",
            tmdbId: 4,
            kind: "tv",
            title: "测试剧",
            inventoryState: "ready",
            seasons: [1, 2],
          });
        }
        if (url.includes("/workspace")) {
          return Response.json({
            kind: "tv",
            tmdbId: 4,
            scope: "season",
            season: 1,
            goal: null,
            seasons: [1, 2],
            inventory: { present: 1, verified: 1, managed: 1 },
          });
        }
        if (url.includes("/batches/run-s2")) {
          return Response.json({
            id: "run-s2",
            kind: "tv",
            tmdbId: 4,
            scope: "season",
            season: 2,
            goal: "4k_hdr10_hevc",
            mode: "recommended",
            state: "completed",
            counts: {
              total: 1, queued: 0, running: 0, waiting: 0, review: 0,
              completed: 1, failed: 0, cancelled: 0,
            },
            members: [],
            createdAt: "2026-12-24T10:00:00+00:00",
            deadlineAt: "2026-12-25T10:00:00+00:00",
            additionalBytes: 0,
            maxAdditionalBytes: 0,
            protectionUntil: null,
            canCancel: false,
          });
        }
        if (url.includes("/batches")) {
          return Response.json({ items: [] });
        }
        return Response.json({});
      }),
    );

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/library/tv-4/wash?season=1&view=history&run=run-s2"]}>
          <Routes>
            <Route path="/library/:mediaId/wash" element={<WashWorkspacePage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(screen.queryByText("正在核对库存…")).toBeNull());
    expect(screen.queryByText("run-s2")).toBeNull();
  });
});

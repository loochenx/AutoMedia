import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { JobTrackerProvider } from "../contexts/JobTrackerContext";

vi.mock("../contexts/AuthContext", () => ({ useAuth: () => ({ authenticated: true }) }));

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => key === "mediaauto.activeJobs.v1"
      ? JSON.stringify([{ id: "job:one", addedAt: Date.now() }]) : null,
    setItem: vi.fn(),
  });
});
afterEach(() => {
  cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers();
});

function mount() {
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>
    <JobTrackerProvider><p>page</p></JobTrackerProvider>
  </MemoryRouter></QueryClientProvider>);
}

const result = () => new Response(JSON.stringify({ items: [], missingIds: [] }), {
  headers: { "Content-Type": "application/json" },
});

it("切回页面会替换已有轮询定时器，不增加轮询链", async () => {
  const fetcher = vi.fn(async () => result());
  vi.stubGlobal("fetch", fetcher);
  let hidden = false;
  vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
  mount();
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(fetcher).toHaveBeenCalledTimes(1);
  for (let i = 0; i < 2; i++) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
      hidden = true; document.dispatchEvent(new Event("visibilitychange"));
      hidden = false; document.dispatchEvent(new Event("visibilitychange"));
    });
  }
  expect(fetcher).toHaveBeenCalledTimes(3);
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  expect(fetcher).toHaveBeenCalledTimes(3);
  await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
  expect(fetcher).toHaveBeenCalledTimes(4);
});

it("慢请求尚未完成时可见性变化不会再发同一个查询，错误后仍可恢复", async () => {
  let reject!: (error: Error) => void;
  const fetcher = vi.fn().mockImplementationOnce(() => new Promise((_resolve, failed) => { reject = failed; }))
    .mockImplementation(async () => result());
  vi.stubGlobal("fetch", fetcher);
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  mount();
  await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
  expect(fetcher).toHaveBeenCalledTimes(1);
  await act(async () => { reject(new Error("offline")); });
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it.each(["read", "write"])("浏览器拒绝存储 %s 时页面仍可打开", async (failure) => {
  vi.stubGlobal("localStorage", {
    getItem: () => { if (failure === "read") throw new DOMException("Storage blocked", "SecurityError"); return null; },
    setItem: () => { throw new DOMException("Storage full", "QuotaExceededError"); },
  });
  vi.stubGlobal("fetch", vi.fn(async () => result()));
  await act(async () => { mount(); });
  expect(screen.getByText("page")).toBeInTheDocument();
});

it("完成扫描只刷新相关业务缓存，同一终态不重复刷新", async () => {
  let state = 'running';
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ items: [
    { id: 'job:one', state, title: 'scan', module: 'system', kind: 'asset_inventory_scan' },
  ], missingIds: [] }), { headers: { 'Content-Type': 'application/json' } })));
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, 'invalidateQueries');
  render(<QueryClientProvider client={client}><MemoryRouter><JobTrackerProvider><p>page</p></JobTrackerProvider></MemoryRouter></QueryClientProvider>);
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(invalidate).not.toHaveBeenCalled();
  state = 'succeeded';
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['library'] });
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ['library-item'] });
  expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ['resources'] });
  const count = invalidate.mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(invalidate).toHaveBeenCalledTimes(count);
  client.clear();
});

it("单条订阅核对退避时降频，完成时只刷新当前订阅的详情", async () => {
  let state = "waiting_retry";
  const nextRunAt = new Date(Date.now() + 15 * 60_000).toISOString();
  const fetcher = vi.fn(async () => new Response(JSON.stringify({ items: [
    { id: "job:one", state, title: "订阅缺集核对", module: "system", kind: "subscription_reconcile", subscriptionId: "sub-1", nextRunAt },
  ], missingIds: [] }), { headers: { "Content-Type": "application/json" } }));
  vi.stubGlobal("fetch", fetcher);
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  render(<QueryClientProvider client={client}><MemoryRouter><JobTrackerProvider><p>page</p></JobTrackerProvider></MemoryRouter></QueryClientProvider>);
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(invalidate).not.toHaveBeenCalled();

  state = "succeeded";
  await act(async () => { await vi.advanceTimersByTimeAsync(57_000); });
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["subscription", "sub-1"], exact: true });
  expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ["subscription"] });
  expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ["asset-inventory"] });
  const count = invalidate.mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(invalidate).toHaveBeenCalledTimes(count);
  client.clear();
});

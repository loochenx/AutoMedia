import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { JobTrackerProvider, useJobFollow } from "../features/jobs/JobTrackerContext";

vi.mock("../features/auth/AuthContext", () => ({ useAuth: () => ({ authenticated: true }) }));

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => key === "automedia.activeJobs.v1"
      ? JSON.stringify([{ id: "job:one", addedAt: Date.now() }]) : null,
    setItem: vi.fn(),
  });
});
afterEach(() => {
  cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers();
});

function mount() {
  return render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>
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
  await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("请求一直没有响应时会超时并重新轮询", async () => {
  let signal: AbortSignal | null | undefined;
  const fetcher = vi.fn().mockImplementationOnce((_path: string, init: RequestInit) => {
    signal = init.signal;
    return new Promise((_resolve, reject) => {
      signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
    });
  }).mockImplementation(async () => result());
  vi.stubGlobal("fetch", fetcher);
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  mount();
  await act(async () => { await vi.advanceTimersByTimeAsync(8000); });
  expect(signal?.aborted).toBe(true);
  expect(fetcher).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("连续断连会降低请求频率，恢复后回到正常轮询", async () => {
  const fetcher = vi.fn()
    .mockRejectedValueOnce(new TypeError("offline"))
    .mockRejectedValueOnce(new TypeError("offline"))
    .mockImplementation(async () => result());
  vi.stubGlobal("fetch", fetcher);
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  mount();
  await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
  expect(fetcher).toHaveBeenCalledTimes(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(11_999); });
  expect(fetcher).toHaveBeenCalledTimes(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(fetcher).toHaveBeenCalledTimes(3);
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(fetcher).toHaveBeenCalledTimes(4);
});

it("网络恢复时立即刷新，离开页面会取消正在进行的查询", async () => {
  let signal: AbortSignal | null | undefined;
  const fetcher = vi.fn().mockRejectedValueOnce(new TypeError("offline"))
    .mockImplementation((_path: string, init: RequestInit) => {
      signal = init.signal;
      return new Promise((_resolve, reject) => {
        signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
      });
    });
  vi.stubGlobal("fetch", fetcher);
  vi.spyOn(document, "hidden", "get").mockReturnValue(false);
  const view = mount();
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(fetcher).toHaveBeenCalledTimes(1);
  await act(async () => { window.dispatchEvent(new Event("online")); });
  expect(fetcher).toHaveBeenCalledTimes(2);
  await act(async () => { view.unmount(); });
  expect(signal?.aborted).toBe(true);
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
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


it("只读旧记录不归入本浏览器待处理，真正的选择仍在待处理", async()=>{
  const ids=["media:old","media:select","media:blocked"];
  vi.stubGlobal("localStorage",{getItem:(key:string)=>key==="automedia.activeJobs.v1"?JSON.stringify(ids.map(id=>({id,addedAt:Date.now()}))):null,setItem:vi.fn()});
  vi.stubGlobal("fetch", vi.fn(async()=>new Response(JSON.stringify({items:[
    {id:ids[0],state:"failed",watchReason:"record",kind:"media_pipeline",title:"旧记录"},
    {id:ids[1],state:"waiting_user",kind:"media_pipeline",canSelectCandidate:true,title:"要选源"},
    {id:ids[2],state:"waiting_resource",watchReason:"no_selectable_source",kind:"media_pipeline",title:"暂时无源"}
  ],missingIds:[]}),{headers:{"Content-Type":"application/json"}})));
  function Follow(){const follow=useJobFollow();return <><p>{follow.summary}</p>{follow.content}</>}
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><JobTrackerProvider><Follow/></JobTrackerProvider></MemoryRouter></QueryClientProvider>);
  await act(async()=>{await vi.advanceTimersByTimeAsync(0)});
  expect(screen.getByText(/本浏览器跟进 3 项任务/)).toHaveTextContent("1 项转存记录、1 项待处理、1 项在等待");
  expect(screen.getByRole("button",{name:/旧记录.*转存记录/}).textContent).toContain("转存记录");
});

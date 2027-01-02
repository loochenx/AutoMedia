import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TransferObservation } from "../features/jobs/components/TransferObservation";

function observe(availability: string, original: string) {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
    availability, scopeKey: null, checkedAt: null,
    latest: availability === "resolved" ? "completed" : "unconfirmed",
    confirmed: availability === "resolved" ? "completed" : null,
    confirmedAt: availability === "resolved" ? "2026-12-31T02:30:00Z" : null,
  }), { headers: { "Content-Type": "application/json" } })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><TransferObservation jobId="one" parentUpdatedAt={0} original={original} /></QueryClientProvider>);
}

describe("本地转存证据", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
  it("已交付的原始请求凭据单独可见，不暗示刚刚查询了 115", async () => {
    observe("resolved", "结果未确认");
    expect(await screen.findByText(/本地交付凭据已确认/)).toBeVisible();
    expect(screen.getByText("结果未确认")).toBeVisible();
    expect(screen.queryByRole("button",{name:"查询本条 115 状态"})).toBeNull();
  });
  it("没有原请求绑定时不显示完成或者远端查询", async () => {
    observe("unbound", "结果未确认");
    expect(await screen.findByText(/缺少原请求绑定/)).toBeVisible();
    expect(screen.queryByText(/本地交付凭据已确认/)).toBeNull();
    expect(screen.queryByRole("button",{name:"查询本条 115 状态"})).toBeNull();
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { RuntimeSettings } from "../features/system/config/RuntimePanels";

const baseSettings = {
  tempDir: "/temp",
  targetDir: "/media",
  localMediaRoot: "/media",
  redirectBaseURL: "http://192.168.0.4:11580",
  resourcePrewarmScope: "subscriptions",
  organizeDedupeRule: "quality",
};

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderResourcesTab() {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).split("?")[0];
    if (path === "/api/v1/settings") return response(baseSettings);
    if (path === "/api/v1/drives") return response([]);
    return response({ status: "ok" });
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/config?tab=resources"]}>
        <RuntimeSettings tab="resources" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("资源预热范围", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  // 「订阅媒体」和「仅新缺集」光看名字分不出差别，差的是新建订阅那一次。
  it("每一档都说清楚 AutoMedia 自己会在什么时候去检索", async () => {
    renderResourcesTab();
    const select = await screen.findByLabelText("资源预热范围");
    expect(screen.getByText(/新建订阅或发现缺集时检索/)).toBeTruthy();

    fireEvent.click(within(select).getByRole("button", { name: "仅新缺集" }));
    expect(within(select).getByRole("button", {name:"仅新缺集"})).toHaveAttribute("aria-pressed","true");
    expect(screen.queryByText(/仅发现新缺集时检索/)).toBeNull();

    fireEvent.click(within(select).getByRole("button", { name: "停用" }));
    expect(within(select).getByRole("button", {name:"停用"})).toHaveAttribute("aria-pressed","true");
    expect(screen.queryByText(/仅手动检索/)).toBeNull();
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { RuntimeSettings } from "../pages/configRuntime";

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
  it("每一档都说清楚 MediaAuto 自己会在什么时候去检索", async () => {
    renderResourcesTab();
    const select = await screen.findByLabelText("资源预热范围");
    expect(screen.getByText(/本地库存发现新缺集或新建订阅时，自动检索 PanSou/)).toBeTruthy();

    fireEvent.change(select, { target: { value: "missing" } });
    expect(screen.getByText(/仅在 本地库存发现新缺集时自动检索/)).toBeTruthy();

    fireEvent.change(select, { target: { value: "disabled" } });
    // 停用不等于按钮消失，这一句是为了不让人以为功能没了。
    expect(screen.getByText(/仍可手动预热/)).toBeTruthy();
  });
});

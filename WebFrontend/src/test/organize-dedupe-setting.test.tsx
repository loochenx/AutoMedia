import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

function renderResourcesTab(settings: Record<string, unknown>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const path = String(input).split("?")[0];
    if (path === "/api/v1/settings") return response(settings);
    if (path === "/api/v1/drives") return response([]);
    return response({ status: "ok" });
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/config?tab=resources"]}>
        <RuntimeSettings tab="resources" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

describe("候选优选规则", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("两个选项都在，默认停在画质优先", async () => {
    renderResourcesTab(baseSettings);
    const select = await screen.findByLabelText("候选优选规则");

    expect(within(select).getByRole("button", { name: "画质优先", pressed: true })).toBeVisible();
    expect(within(select).getByRole("button", { name: "文件大小优先", pressed: false })).toBeVisible();
  });

  it("提示文案随选项改变，说清按什么比", async () => {
    const fetchMock = renderResourcesTab(baseSettings);
    const select = await screen.findByLabelText("候选优选规则");
    expect(screen.getByText(/分辨率、动态范围、位深/)).toBeTruthy();

    fireEvent.click(within(select).getByRole("button", { name: "文件大小优先" }));
    expect(screen.queryByText(/同集候选优先选择较大文件/)).toBeNull();
    expect(screen.getByText(/已有版本保持不变/)).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: /保存设置/ }));
    await waitFor(() => {
      const saved = fetchMock.mock.calls.find(([, init]) => (init as RequestInit)?.method === "PATCH");
      expect(saved).toBeTruthy();
      expect(JSON.parse(String((saved![1] as RequestInit).body))).toEqual({ organizeDedupeRule: "size" });
    });
  });
});

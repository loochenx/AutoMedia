import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConnectionAlert } from "../components/ConnectionAlert";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    headers: { "Content-Type": "application/json" },
  });
}

function LocationText() {
  const location = useLocation();
  return <span data-testid="location">{location.search}</span>;
}

function renderAlert(drive: Record<string, unknown>) {
  vi.stubGlobal("fetch", vi.fn(async () => response({ connections: { drives: [drive] } })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/dashboard"]}>
        <ConnectionAlert />
        <LocationText />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("115 全局状态提醒", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("Cookie 失效时显示提醒并跳转到 115 配置", async () => {
    renderAlert({ credentialConfigured: true, credentialValid: false, circuitState: "open" });

    expect(await screen.findByText("115 Cookie 已失效，自动转存与目录检查已暂停")).toBeInTheDocument();
    screen.getByRole("button", { name: "更新 Cookie" }).click();
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("section=services&tab=115"));
  });

  it("优先显示熔断状态，其次显示未配置状态", async () => {
    const { unmount } = renderAlert({ credentialConfigured: true, credentialValid: true, circuitState: "open" });
    expect(await screen.findByText("115 请求已暂停，请稍后重试")).toBeInTheDocument();
    unmount();

    renderAlert({ credentialConfigured: false, credentialValid: null, circuitState: "closed" });
    expect(await screen.findByText("尚未配置 115 Cookie，转存与目录检查不可用")).toBeInTheDocument();
  });

  it("Cookie 正常时不显示提醒", async () => {
    renderAlert({ credentialConfigured: true, credentialValid: true, circuitState: "closed" });
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
  });
});

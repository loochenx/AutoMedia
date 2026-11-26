import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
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
  vi.stubGlobal("fetch", vi.fn(async () => response({ pan115: [drive] })));
  return renderStatus();
}

function renderStatus() {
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
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("tab=115"));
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

  it("服务断连时显示重试入口，恢复连接后清除提醒", async () => {
    const fetcher = vi.fn()
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(response({ pan115: [] }));
    vi.stubGlobal("fetch", fetcher);
    renderStatus();
    expect(await screen.findByRole("alert", { name: "服务连接状态" })).toHaveTextContent("暂时无法连接服务，正在重试");
    fireEvent.click(screen.getByRole("button", { name: "重试连接" }));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    expect(fetcher).toHaveBeenCalledTimes(2);
  });
});

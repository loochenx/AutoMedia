import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { IntegrationsPage } from "../pages/IntegrationsPage";

const server = {
  id: "FnEmby",
  name: "FnEmby",
  url: "http://192.168.0.4:8096",
  apiKeyConfigured: true,
};

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPanel() {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (path === "/api/v1/servers" && !init?.method) return response([server]);
    if (path === "/api/v1/library-mappings") return response([]);
    return response({ status: "ok" });
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/integrations?tab=emby"]}>
        <IntegrationsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

describe("Emby 服务器编辑", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("更多菜单里既能编辑也能删除", async () => {
    renderPanel();
    expect((await screen.findAllByText("FnEmby")).length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole("button", { name: "更多" }));
    expect(screen.getByRole("menuitem", { name: "编辑" })).toBeEnabled();
    expect(screen.getByRole("menuitem", { name: "删除" })).toBeInTheDocument();
  });

  it("编辑弹窗带出现有地址，改完发 PUT", async () => {
    const fetchMock = renderPanel();
    expect((await screen.findAllByText("FnEmby")).length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole("button", { name: "更多" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "编辑" }));

    const dialog = screen.getByRole("dialog", { name: "编辑 FnEmby" });
    expect(dialog).toBeInTheDocument();
    expect(screen.getByLabelText("服务器地址")).toHaveValue("http://192.168.0.4:8096");
    // 改地址不该逼用户重新翻一遍 API Key。
    expect(screen.getByLabelText("API Key")).toHaveValue("");
    expect(screen.getByRole("button", { name: "验证并保存" })).toBeEnabled();

    fireEvent.change(screen.getByLabelText("服务器地址"), { target: { value: "http://172.17.0.1:8096" } });
    fireEvent.click(screen.getByRole("button", { name: "验证并保存" }));

    // 保存成功后弹窗自己关掉，提示随之卸载，所以直接盯请求。
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "编辑 FnEmby" })).not.toBeInTheDocument());
    const call = fetchMock.mock.calls.find(([path, init]) => String(path) === "/api/v1/servers/FnEmby" && (init as RequestInit)?.method === "PUT");
    expect(call).toBeTruthy();
    // 留空的 API Key 根本不传，后端才会沿用已存的那份。
    expect(JSON.parse(String((call![1] as RequestInit).body))).toEqual({
      name: "FnEmby",
      url: "http://172.17.0.1:8096",
    });
  });
});

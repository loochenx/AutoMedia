import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { RuntimeSettings } from "../pages/configRuntime";

const baseSettings = {
  tempDir: "/temp",
  targetDir: "/media",
  localMediaRoot: "/media",
  redirectBaseURL: "http://192.168.0.4:11580",
  httpProxy: "http://192.168.0.12:6152",
  embyBaseURL: "http://172.17.0.1:8096",
  tmdbAPIBaseURL: "https://api.tmdb.org/3",
  tmdbAPIBaseURLChoices: ["https://api.tmdb.org/3", "https://api.themoviedb.org/3"],
  tmdbUseProxy: true,
  resourcePrewarmScope: "subscriptions",
};

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderNetworkTab(settings: Record<string, unknown>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const path = String(input).split("?")[0];
    if (path === "/api/v1/settings") return response(settings);
    if (path === "/api/v1/drives") return response([]);
    return response({ status: "ok" });
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/config?tab=network"]}>
        <RuntimeSettings tab="network" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

describe("TMDB 网络设置", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("接口地址是下拉选择，不再手输", async () => {
    renderNetworkTab(baseSettings);
    const select = await screen.findByLabelText("TMDB 接口地址");

    expect(select.tagName).toBe("SELECT");
    expect(Array.from(select.querySelectorAll("option")).map((option) => option.value)).toEqual([
      "https://api.tmdb.org/3",
      "https://api.themoviedb.org/3",
    ]);
    expect(select).toHaveValue("https://api.tmdb.org/3");
  });

  it("手改进配置文件的自定义地址仍然选得中", async () => {
    renderNetworkTab({
      ...baseSettings,
      tmdbAPIBaseURL: "https://tmdb.example.com/3",
      tmdbAPIBaseURLChoices: [...baseSettings.tmdbAPIBaseURLChoices, "https://tmdb.example.com/3"],
    });
    const select = await screen.findByLabelText("TMDB 接口地址");

    expect(select).toHaveValue("https://tmdb.example.com/3");
    expect(screen.getByRole("option", { name: /自定义/ })).toBeInTheDocument();
  });

  it("后端还没带候选列表时也不会变成空下拉", async () => {
    const { tmdbAPIBaseURLChoices: _unused, ...withoutChoices } = baseSettings;
    renderNetworkTab(withoutChoices);
    const select = await screen.findByLabelText("TMDB 接口地址");

    expect(Array.from(select.querySelectorAll("option")).map((option) => option.value)).toEqual([
      "https://api.tmdb.org/3",
      "https://api.themoviedb.org/3",
    ]);
    expect(select).toHaveValue("https://api.tmdb.org/3");
  });

  it("代理开关只改 TMDB 这一条链路", async () => {
    const fetchMock = renderNetworkTab(baseSettings);
    const toggle = await screen.findByRole("switch", { name: "TMDB 请求走 HTTP 代理" });

    expect(toggle).toBeChecked();
    expect(toggle).toBeEnabled();
    fireEvent.click(toggle);
    fireEvent.click(screen.getByRole("button", { name: "保存设置" }));

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH");
      expect(call).toBeTruthy();
      expect(JSON.parse(String(call![1]?.body))).toEqual({ tmdbUseProxy: false });
    });
  });

  it("没配代理时开关无从谈起，直接禁用", async () => {
    renderNetworkTab({ ...baseSettings, httpProxy: "" });
    expect(await screen.findByRole("switch", { name: "TMDB 请求走 HTTP 代理" })).toBeDisabled();
  });
});

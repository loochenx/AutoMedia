import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { RuntimeSettings, RuntimeTab } from "../pages/configRuntime";

const baseSettings = {
  tempDir: "/temp",
  targetDir: "/media",
  localMediaRoot: "/media",
  redirectBaseURL: "http://192.168.0.4:11580",
  httpProxy: "",
  embyBaseURL: "http://172.17.0.1:8096",
  tmdbAPIBaseURL: "https://api.tmdb.org/3",
  resourcePrewarmScope: "subscriptions",
  organizeDedupeRule: "quality",
};

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderTab(tab: RuntimeTab) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).split("?")[0];
    if (path === "/api/v1/settings") return response(baseSettings);
    if (path === "/api/v1/drives") return response([]);
    return response({ status: "ok" });
  }));
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[`/config?tab=${tab}`]}>
        <RuntimeSettings tab={tab} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

// 每个字段跟哪些字段是一回事，以前只能靠先验知识猜。分组是这些设置里唯一
// 说明「谁和谁一起工作」的地方，所以这里断言的是归属，不是有几张卡片。
describe("运行设置分组", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("两个 115 目录归到一起，本地路径和对外地址归到另一起", async () => {
    renderTab("paths");
    const cloud = (await screen.findByText("115 网盘目录")).closest("section");
    const local = screen.getByText("本地与外部地址").closest("section");

    expect(cloud?.textContent).toContain("115 临时目录");
    expect(cloud?.textContent).toContain("115 媒体目录");
    expect(cloud?.textContent).not.toContain("公开重定向地址");
    expect(local?.textContent).toContain("NAS 本地根目录");
    expect(local?.textContent).toContain("公开重定向地址");
  });

  it("TMDB 的地址和它的代理开关待在同一张卡里", async () => {
    renderTab("network");
    const tmdb = (await screen.findByText("TMDB 元数据")).closest("section");

    expect(tmdb?.textContent).toContain("TMDB 接口地址");
    expect(tmdb?.textContent).toContain("TMDB 请求走 HTTP 代理");
    // 代理本身供 Telegram 等请求共用，不属于 TMDB。
    expect(tmdb?.textContent).not.toContain("留空不使用");
    expect(screen.getByText("出站代理").closest("section")?.textContent).toContain("HTTP 代理");
  });

  it("检索和整理是两件事，各占一张卡", async () => {
    renderTab("resources");
    const search = (await screen.findByText("自动检索")).closest("section");
    const organize = screen.getByText("整理入库").closest("section");

    expect(search?.textContent).toContain("资源预热范围");
    expect(organize?.textContent).toContain("整理去重规则");
    expect(search?.textContent).not.toContain("整理去重规则");
  });
});

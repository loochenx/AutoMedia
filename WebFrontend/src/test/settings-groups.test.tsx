import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { RuntimeSettings, RuntimeTab } from "../features/system/config/RuntimePanels";

const baseSettings = {
  tempDir: "/temp",
  targetDir: "/media",
  localMediaRoot: "/media",
  redirectBaseURL: "http://192.168.0.4:11580",
  httpProxy: "",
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

function renderTab(tab: RuntimeTab, overrides = {}) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).split("?")[0];
    if (path === "/api/v1/settings") return response({ ...baseSettings, ...overrides });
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
    expect(cloud?.textContent).not.toContain("重定向地址");
    expect(local?.textContent).toContain("NAS 本地根目录");
    expect(local?.textContent).toContain("重定向地址");
  });

  it("播放地址仅空白时提示局域网可用，填入后不再显示", async () => {
    renderTab("paths", {redirectBaseURL: ""});
    const field = await screen.findByLabelText("重定向地址");
    expect(field).toHaveAccessibleDescription("填写播放器能访问的地址，局域网即可。");
    fireEvent.change(field, {target:{value:"http://player.example.test:11580"}});
    expect(screen.queryByText(/局域网即可/)).toBeNull();
  });

  it("TMDB 的地址和它的代理开关待在同一张卡里", async () => {
    renderTab("network");
    const tmdb = (await screen.findByText("TMDB 元数据")).closest("section");

    expect(tmdb?.textContent).toContain("TMDB 接口地址");
    expect(tmdb?.textContent).toContain("TMDB 请求走 HTTP 代理");
    // 代理本身供 Telegram 等请求共用，不属于 TMDB。
    expect(tmdb?.textContent).not.toContain("留空不使用");
    expect(screen.getByLabelText("HTTP 代理")).toBeVisible();
    expect(screen.queryByText("出站代理")).toBeNull();
  });

  it("检索和整理是两件事，各占一张卡", async () => {
    renderTab("resources");
    const search = (await screen.findByText("PanSou 检索")).closest("section");
    const organize = screen.getByText("整理入库").closest("section");

    expect(search?.textContent).toContain("资源预热范围");
    expect(organize?.textContent).toContain("候选优选规则");
    expect(search?.textContent).not.toContain("候选优选规则");
  });
});

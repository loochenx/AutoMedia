import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Emby, TelegramChannels, jobStatusInterval } from "../pages/configServices";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPanel(panel: ReactNode, routes: Record<string, unknown>) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).split("?")[0];
    return response(path in routes ? routes[path] : {});
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/config"]}>{panel}</MemoryRouter>
    </QueryClientProvider>,
  );
}

const server = { id: "s1", name: "家庭 Emby", url: "http://192.168.0.4:8096", apiKeyConfigured: true };

describe("Emby 面板", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("添加表单收在弹窗里，不再常驻半幅页面", async () => {
    renderPanel(<Emby />, { "/api/v1/servers": [server], "/api/v1/library-mappings": [] });
    expect(await screen.findByText("http://192.168.0.4:8096")).toBeInTheDocument();

    expect(screen.queryByRole("dialog", { name: "添加 Emby" })).not.toBeInTheDocument();
    // 只有一个面板，添加不再占掉一整栏。
    expect(document.querySelectorAll(".two-column")).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: "添加 Emby" }));
    expect(screen.getByRole("dialog", { name: "添加 Emby" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "验证并添加" })).toBeInTheDocument();
  });

  it("删除收进更多菜单，同步不在配置里触发", async () => {
    renderPanel(<Emby />, { "/api/v1/servers": [], "/api/v1/library-mappings": [] });
    expect(await screen.findByText("尚未配置 Emby")).toBeInTheDocument();

    // 同步是运行动作，配置中心只留个指路的链接，真正触发在「计划与维护」。
    expect(screen.queryByRole("button", { name: "同步媒体库" })).toBeNull();
    expect(screen.getByRole("link", { name: "同步媒体库" }).getAttribute("href")).toBe("/maintenance");
    expect(screen.getByRole("button", { name: "添加 Emby" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "删除" })).not.toBeInTheDocument();
  });

  it("没读取媒体库之前也看得见已保存的分类映射", async () => {
    renderPanel(<Emby />, {
      "/api/v1/servers": [server],
      "/api/v1/library-mappings": [
        { serverId: "s1", category: "电影", libraryId: "l1", libraryName: "电影库" },
      ],
    });
    expect(await screen.findByText("电影库")).toBeInTheDocument();
    // 未映射的分类也要露出来，而不是整栏空白。
    expect(screen.getAllByText("未映射")).toHaveLength(3);
    expect(screen.getByRole("button", { name: "读取 Emby 媒体库" })).toBeInTheDocument();
  });
});

describe("Telegram 频道面板", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  const authorized = {
    "/api/v1/telegram/account": { configured: true, status: "authorized" },
    "/api/v1/telegram/channels": [
      { id: "c1", channelId: "-100111", title: "资源频道", trustScore: 50, enabled: true, accessState: "available" },
    ],
    "/api/v1/telegram/index/status": {},
    "/api/v1/telegram/access-codes/status": {},
    "/api/v1/telegram/access-codes/reconcile/status": {},
  };

  const indexed = {
    ...authorized,
    "/api/v1/telegram/index/status": {
      jobId: "j1", state: "completed", processedCount: 92748, resourceCount: 575,
      uniqueResourceCount: 1, bodyLinkCount: 263, entityLinkCount: 445,
      buttonLinkCount: 0, unresolved115Count: 674,
      // 快照里的 id 是白名单行的 id（c1），不是 Telegram 频道号（-100111）：后端
      // 取的是 telegram_recent_index_channel.channel_id，那一列 FK 指向
      // telegram_channel(id)。这两个值写反过一次，回填就整段不显示。
      channels: [
        { id: "c1", title: "资源频道", state: "completed", processedCount: 89371, resourceCount: 333 },
      ],
    },
  };

  it("添加频道收在弹窗里，账号与频道不再五五分栏", async () => {
    renderPanel(<TelegramChannels />, authorized);
    expect(await screen.findByText("资源频道")).toBeInTheDocument();

    expect(document.querySelectorAll(".two-column")).toHaveLength(0);
    expect(screen.queryByRole("dialog", { name: "添加频道" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "添加频道" }));
    const dialog = screen.getByRole("dialog", { name: "添加频道" });
    expect(dialog).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "解析频道" })).toBeDisabled();
  });

  it("移除收进更多菜单，索引与访问码只留统计不留触发", async () => {
    renderPanel(<TelegramChannels />, authorized);
    expect(await screen.findByText("资源频道")).toBeInTheDocument();

    expect(screen.queryByRole("button", { name: "移除" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "更多操作：资源频道" }));
    expect(screen.getByRole("menuitem", { name: "移除" })).toBeInTheDocument();

    // 触发搬去了「计划与维护」，统计留在这儿——状态贴着被观察的对象才有用。
    // 名字也从 operationLabels 取，同一件事不该在两个页面上叫两个名。
    const tiles = document.querySelectorAll(".action-tiles > div");
    expect(tiles).toHaveLength(3);
    tiles.forEach((tile) => {
      expect(tile.querySelector("button")).toBeNull();
      expect(tile.querySelector("strong")).toBeTruthy();
      expect(tile.querySelector("span.muted")).toBeTruthy();
    });
    expect(screen.getByText("索引最近消息")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "计划与维护" }).getAttribute("href")).toBe("/maintenance");
  });

  it("一个频道只列一行，进度贴在这一行上", async () => {
    renderPanel(<TelegramChannels />, indexed);
    // 索引快照过去自己再列一遍频道，同一个名字在一屏里出现两次。现在只剩白名单
    // 这一份，进度回填到它自己的行上。
    // fixture 里 id 和 channelId 是两个不同的值，所以这几条断言同时守着对表的键：
    // 拿 channelId 去查快照会一条都对不上，下面的数字就会整段消失。
    expect(await screen.findAllByText("资源频道")).toHaveLength(1);
    expect(screen.queryByText("各频道进度")).not.toBeInTheDocument();
    const row = screen.getByText("资源频道").closest("article");
    expect(row).toHaveTextContent("已读 89,371 条消息");
    expect(row).toHaveTextContent("找到 333 个链接");
    // 按钮还在同一行，配置和进度不再各占一块。
    expect(row?.querySelector(".row-actions")).toBeTruthy();
  });

  it("白名单和索引进度各挂一个标题，解析诊断默认收起", async () => {
    renderPanel(<TelegramChannels />, indexed);
    await screen.findByText("资源频道");
    expect(screen.getByRole("heading", { name: "频道白名单" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "索引进度" })).toBeInTheDocument();

    // 四个数字是解析器自检，不驱动操作；摊开摆着会被当成可以相加的一排。
    const details = document.querySelector("details.index-diagnostics") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    expect(screen.getByText("解析诊断")).toBeInTheDocument();

    // 标签和数字是 dt/dd，不再是两个挤在一起的内联兄弟。
    const first = details.querySelector("dl > div");
    expect(first?.querySelector("dt")?.textContent).toBe("正文命中");
    expect(first?.querySelector("dd")?.textContent).toBe("263");
    expect(details).toHaveTextContent("加起来会大于链接总数");
  });

  it("没登录、零频道的时候，不说频道正常", async () => {
    renderPanel(<TelegramChannels />, {
      "/api/v1/telegram/account": { configured: true, status: "unauthorized" },
      "/api/v1/telegram/channels": [],
    });
    expect(await screen.findByText("请先登录")).toBeInTheDocument();

    // 以前健康度取不到就当 ok，页头挂着绿色的「频道正常」，正下方写着「请先
    // 登录」，旁边是个灰掉的「添加频道」——三个信号互相矛盾。没有频道可读的
    // 时候，健康度没有内容可说。
    expect(screen.queryByText("频道正常")).toBeNull();
    expect(screen.queryByText("频道状态未知")).toBeNull();
    // 那句提示只有 error / retrying 两支有话可说，落到别的分支会渲染成一句
    // 凭空的「0 个频道不可访问」。
    expect(screen.queryByText(/个频道不可访问/)).toBeNull();
  });

  it("有频道在读，出问题才既挂徽标又给数目", async () => {
    renderPanel(<TelegramChannels />, {
      ...authorized,
      "/api/v1/telegram/account": {
        configured: true, status: "authorized", channelHealth: "error", channelErrorCount: 2,
      },
    });
    expect(await screen.findByText("频道同步异常")).toBeInTheDocument();
    expect(screen.getByText("2 个频道不可访问")).toBeInTheDocument();
  });

  it("六位数分位，不用一位一位数", async () => {
    renderPanel(<TelegramChannels />, indexed);
    expect(await screen.findByText(/92,748 条/)).toBeInTheDocument();
  });
});

// 三个进度端点闲着也每 3 秒问一次，而后端算那两个计数要重扫 resource_origin。
// 档位判断是纯函数，单独钉住——用假时钟跑轮询本身只会得到一个会偶发的测试。
describe("索引进度的轮询间隔", () => {
  const visible = (hidden: boolean) =>
    vi.spyOn(document, "hidden", "get").mockReturnValue(hidden);

  afterEach(() => vi.restoreAllMocks());

  it("页面藏起来就完全不问", () => {
    visible(true);
    expect(jobStatusInterval("running")).toBe(false);
    expect(jobStatusInterval("idle")).toBe(false);
  });

  it("作业停着退到 30 秒", () => {
    visible(false);
    for (const state of ["idle", "succeeded", "failed", "cancelled", "completed"]) {
      expect(jobStatusInterval(state)).toBe(30_000);
    }
  });

  it("作业在跑保持 3 秒", () => {
    visible(false);
    for (const state of ["queued", "running", "waiting_user", "waiting_resource", "waiting_retry"]) {
      expect(jobStatusInterval(state)).toBe(3000);
    }
  });

  it("认不出来的状态按在跑算，不让进度停在旧数字上", () => {
    visible(false);
    expect(jobStatusInterval(undefined)).toBe(3000);
    expect(jobStatusInterval("")).toBe(3000);
    expect(jobStatusInterval("pending")).toBe(3000);
    expect(jobStatusInterval("某个以后才加的状态")).toBe(3000);
  });
});

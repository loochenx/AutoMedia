import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Pansou } from "../features/system/config/PansouPanel";
import { TelegramBot } from "../features/system/config/telegram/TelegramBotPanel";
import { TelegramChannels, jobStatusInterval } from "../features/system/config/TelegramPanel";

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPanel(panel: ReactNode, routes: Record<string, unknown>, entry = "/config") {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).split("?")[0];
    return response(path in routes ? await routes[path] : {});
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[entry]}>{panel}</MemoryRouter>
    </QueryClientProvider>,
  );
}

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

  it("解析期间改地址，旧预览到达后仍不能保存新地址", async () => {
    let resolvePreview!: (value: unknown) => void;
    const preview = new Promise(resolve => { resolvePreview = resolve; });
    renderPanel(<TelegramChannels />, { ...authorized, "/api/v1/telegram/channels/preview": preview });
    await screen.findByText("资源频道");
    fireEvent.click(screen.getByRole("button", { name: "添加频道" }));
    const input = screen.getByLabelText("频道地址");
    fireEvent.change(input, { target: { value: "@first" } });
    const parse = screen.getByRole("button", { name: "解析频道" });
    fireEvent.click(parse);
    fireEvent.change(input, { target: { value: "@second" } });
    resolvePreview([{ title: "第一频道", canSave: true, status: "available" }]);
    await waitFor(() => expect(parse).toBeEnabled());
    expect(screen.queryByText("第一频道")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认保存可用频道" })).not.toBeInTheDocument();
  });

  it("移除收进更多菜单，本地访问码操作仅在展开的统计中显示", async () => {
    renderPanel(<TelegramChannels />, authorized);
    expect(await screen.findByText("资源频道")).toBeInTheDocument();

    expect(screen.queryByRole("button", { name: "移除" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "更多操作：资源频道" }));
    expect(screen.getByRole("menuitem", { name: "移除" })).toBeInTheDocument();

    // No hidden rows or extra boxed panel until the user actually opens the existing disclosure.
    expect(screen.queryByText("索引最近消息")).toBeNull();
    const details = screen.getByText("查看索引统计").closest("details")!;
    details.open = true;
    fireEvent(details, new Event("toggle"));
    expect(screen.getByText("索引最近消息")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "手动回填" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "手动复核" })).toBeEnabled();
    expect(screen.getByRole("link", { name: "计划与维护" }).getAttribute("href")).toBe("/system/maintenance");
  });

  it("维护页直达本地访问码统计，手动动作复用已有 API", async () => {
    renderPanel(<TelegramChannels />, {
      ...authorized,
      "/api/v1/telegram/access-codes/backfill": { state: "completed", jobId: "tgbf_1", recovered: 1 },
      "/api/v1/telegram/access-codes/reconcile": { state: "completed", jobId: "tgrc_1", corrected: 0 },
    }, "/system/config/channels?return=maintenance&operation=telegram.accesscode.backfill");
    expect(await screen.findByRole("button", { name: "手动回填" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "手动回填" }));
    expect(await screen.findByText("本地访问码回填完成")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "手动复核" }));
    expect(await screen.findByText("本地访问码复核完成")).toBeInTheDocument();
    expect(vi.mocked(fetch).mock.calls.filter(([_url, init]) => init?.method === "POST").map(([url]) => url)).toEqual([
      "/api/v1/telegram/access-codes/backfill", "/api/v1/telegram/access-codes/reconcile",
    ]);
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

  it("频道页只显示影响使用的状态，解析器数字留给日志页", async () => {
    renderPanel(<TelegramChannels />, indexed);
    await screen.findByText("资源频道");
    expect(screen.getByRole("heading", { name: "频道白名单" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "索引进度" })).toBeNull();
    expect(screen.getByText("查看索引统计").closest("details")?.open).toBe(false);
    expect(screen.queryByText("正文命中")).toBeNull();
    expect(screen.getByRole("link", {name:"查看索引诊断"})).toHaveAttribute("href","/system/logs?diagnostic=telegram-index");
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
    expect(await screen.findByText("2 个频道不可访问")).toBeInTheDocument();
    expect(screen.queryByText("频道同步异常")).toBeNull();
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

describe("独立凭据操作", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
  it.each([
    {name:"清除 PanSou Token", Panel:Pansou, flag:"pansouTokenConfigured"},
    {name:"清除 Bot Token", Panel:TelegramBot, flag:"tgBotTokenConfigured"},
  ])("$name 不隐藏在展开框内，确认前不会写入", async ({name,Panel,flag}) => {
    renderPanel(<Panel/>, {"/api/v1/settings":{[flag]:true}});
    const action = await screen.findByRole("button", {name});
    expect(action.closest("details")).toBeNull();
    fireEvent.click(action);
    expect(screen.getByRole("dialog", {name})).toBeVisible();
    fireEvent.click(screen.getByRole("button",{name:/^取消$/}));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(vi.mocked(fetch).mock.calls.every(([,init]) => !init?.method || init.method==="GET")).toBe(true);
  });
});

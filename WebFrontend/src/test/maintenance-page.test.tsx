import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { MaintenancePage } from "../features/system/pages/MaintenancePage";

const operations = {
  items: [
    {
      id: "subscription.reconcile", group: "media", schedulable: true, danger: false, available: true,
      requires: null, cron: "0 5 * * *", enabled: true, nextRunAt: "2026-08-29T05:00:00+08:00",
      active: null,
      lastRun: { jobId: "job-1", state: "succeeded", source: "scheduled", completedAt: "2026-08-29T05:02:00+08:00" },
    },
    {
      id: "temp.organize", group: "maintenance", schedulable: true, danger: true, available: true,
      requires: null, cron: "40 4 * * *", enabled: false, nextRunAt: "2026-08-29T04:40:00+08:00",
      active: null, lastRun: null,
    },
    {
      id: "temp.organize.preview", group: "maintenance", schedulable: false, danger: false, available: true,
      requires: null, cron: null, enabled: null, nextRunAt: null, active: null, lastRun: null,
    },
    {
      id: "metadata.rebuild", group: "maintenance", schedulable: false, danger: false,
      available: true, requires: null, cron: null, enabled: null, nextRunAt: null,
      active: null, lastRun: null,
    },
    {
      id: "strm.generate.apply", group: "maintenance", schedulable: false, danger: true,
      available: true, requires: null, cron: null, enabled: null, nextRunAt: null,
      active: null,
      lastRun: { jobId: "job-2", state: "failed", source: "manual", completedAt: "2026-08-30T21:14:00+08:00" },
    },
    {
      id: "telegram.index.recent", group: "resources", schedulable: false, danger: false,
      available: false, unavailableReason: "Telegram 未登录", requires: "telegram",
      cron: null, enabled: null, nextRunAt: null, active: null, lastRun: null,
    },
    {
      id: "telegram.accesscode.backfill", group: "resources", schedulable: false, danger: false,
      available: false, unavailableReason: "请在资源频道中手动处理本地索引", requires: "telegram_channels",
      cron: null, enabled: null, nextRunAt: null, active: null, lastRun: null,
    },
    {
      id: "telegram.accesscode.reconcile", group: "resources", schedulable: false, danger: false,
      available: false, unavailableReason: "请在资源频道中手动处理本地索引", requires: "telegram_channels",
      cron: null, enabled: null, nextRunAt: null, active: null, lastRun: null,
    },
  ],
};

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPage(entry = "/maintenance") {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    calls.push(`${init?.method || "GET"} ${path}`);
    if (path === "/api/v1/operations") return response(operations);
    if (path === "/api/v1/system/strm/orphans") return response({ items: [] });
    return response({ status: "ok" });
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[entry]}>
        <MaintenancePage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return calls;
}

function row(name: string) {
  return screen.getByText(name).closest(".op-row") as HTMLElement;
}

describe("计划与维护", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("从配置返回时只显示原事项，未知键不回退到全局操作", async () => {
    const calls = renderPage("/maintenance?operation=telegram.index.recent");
    await screen.findByText("索引最近消息");
    expect(screen.getAllByRole("button", { name: "立即运行" })).toHaveLength(1);
    expect(screen.getByRole("button", { name: "立即运行" })).toBeDisabled();
    expect(screen.queryByText("整理 115 临时目录")).toBeNull();
    expect(screen.getByRole("link", { name: "查看全部计划" })).toHaveAttribute("href", "/system/maintenance");
    expect(calls.every(call => call.startsWith("GET "))).toBe(true);
    cleanup();
    renderPage("/maintenance?operation=deleted.job");
    await screen.findByText("原维护事项已不可用。");
    expect(screen.queryByRole("button", { name: "立即运行" })).toBeNull();
  });

  it("同一项清理区分预览和执行，预览不会顺带清理，旧的预览链接也不会显示写操作", async () => {
    const calls = renderPage();
    await screen.findByText("整理 115 临时目录");
    const target = within(row("整理 115 临时目录"));
    expect(target.getByRole("button", { name: "整理并移入回收站" })).toBeEnabled();
    fireEvent.click(target.getByRole("button", { name: "预览清理" }));
    await waitFor(() => expect(calls.filter(c => c.startsWith("POST"))).toEqual(["POST /api/v1/operations/temp.organize.preview/run"]));
    cleanup();
    renderPage("/maintenance?operation=temp.organize.preview");
    expect(await screen.findByRole("button", { name: "预览清理" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "整理并移入回收站" })).toBeNull();
  });

  // 这条自动化从「只删空文件夹」扩成了「认领、去重、补库」，名字必须跟着变，
  // 否则用户按名字判断它会做什么，判断的是上一个版本。
  it("临时目录那条叫「整理」，不再叫「清理」", async () => {
    renderPage();
    expect(await screen.findByText("整理 115 临时目录")).toBeTruthy();
    expect(screen.queryByText(/清理 115/)).toBeNull();
  });

  // 这一页收的是「能触发的动作」，能不能定时只是行上的一个属性。上一版按
  // schedulable 过滤，于是另外八个作业在界面上根本没有归宿。
  it("能定时的和只能手动的排在同一张表里", async () => {
    renderPage();
    await screen.findByText("整理 115 临时目录");
    expect(screen.getByText("订阅缺集核对")).toBeTruthy();
    expect(screen.getByText("全量生成 STRM（写入）")).toBeTruthy();
    expect(screen.getByText("重建元数据")).toBeTruthy();
    // 不能定时的行没有排期可说；「只能手动触发」写满八行只是噪声。
    expect(screen.queryByText(/只能手动触发/)).toBeNull();
  });

  it("近期执行可展开查看，未执行不占一行", async () => {
    renderPage();
    await screen.findByText("整理 115 临时目录");
    expect(row("订阅缺集核对").textContent).toMatch(/上次.*成功.*定时触发/);
    expect(within(row("重建元数据")).queryByText(/近 30 天无记录/)).toBeNull();
  });

  // 这行字存在的理由就是「失败了要看得出来」。和「成功」长得一模一样的话，
  // 写它等于没写。
  it("上一次失败了，比「成功」显眼", async () => {
    renderPage();
    await screen.findByText("整理 115 临时目录");
    const failed = within(row("全量生成 STRM（写入）")).getByText("失败");
    expect(failed.className).toContain("op-failed");
    expect(within(row("订阅缺集核对")).getByText("成功").className).toBe("");
  });

  // 「40 4 * * *」看不出是几点，而这一页除了启用停用并没有 cron 编辑器——
  // 原样显示只是把实现细节推给人读。
  it("排期说人话，不认识的式子才原样显示", async () => {
    renderPage();
    await screen.findByText("整理 115 临时目录");
    expect(row("订阅缺集核对").textContent).toContain("每天 05:00");
    expect(row("整理 115 临时目录").textContent).toContain("定时已停用（每天 04:40）");
  });

  // 停用之后「下次 8/29 04:40」还挂在那儿，是上一次算出来的残值，读起来像是
  // 它照样会跑。
  it("定时停用了就不再报「下次」", async () => {
    renderPage();
    await screen.findByText("整理 115 临时目录");
    const target = row("整理 115 临时目录");
    expect(target.textContent).toContain("定时已停用");
    expect(target.textContent).not.toContain("下次");
    expect(within(target).getByRole("button", { name: "启用定时" })).toBeTruthy();
    expect(target.querySelectorAll(".row-actions")).toHaveLength(1);
  });

  // 这条用 emby.sync：它同样可定时，但不动文件，不会被确认框挡住——路由和
  // 二次确认是两件事，混在一条测试里，哪一件坏了都看不出是哪一件。
  it("「立即运行」按 id 打到后端，手动和定时走同一条路", async () => {
    const calls = renderPage();
    await screen.findByText("整理 115 临时目录");
    fireEvent.click(within(row("订阅缺集核对")).getByRole("button", { name: "立即运行" }));
    await waitFor(() => expect(calls).toContain("POST /api/v1/operations/subscription.reconcile/run"));
  });

  it("启用有文件影响的定时计划独立确认，取消不排期也不触发单次运行", async () => {
    const calls = renderPage();
    await screen.findByText("整理 115 临时目录");
    const toggle = within(row("整理 115 临时目录")).getByRole("button", { name: "启用定时" });
    fireEvent.click(toggle);
    const dialog = await screen.findByRole("dialog", { name: "定时运行：整理 115 临时目录" });
    expect(dialog).toHaveTextContent("每天 04:40 自动执行");
    expect(dialog).toHaveTextContent("移入 115 回收站");
    fireEvent.click(within(dialog).getByRole("button", { name: "取消" }));
    expect(calls.filter(c => !c.startsWith("GET "))).toEqual([]);
    fireEvent.click(toggle);
    fireEvent.click(await screen.findByRole("button", { name: "确认启用定时" }));
    await waitFor(() => expect(calls.filter(c => !c.startsWith("GET "))).toEqual(["PUT /api/v1/operations/temp.organize/schedule"]));
  });

  it("会动真文件的动作先问一句，不动文件的直接跑", async () => {
    const calls = renderPage();
    await screen.findByText("整理 115 临时目录");

    fireEvent.click(within(row("重建元数据")).getByRole("button", { name: "立即运行" }));
    await waitFor(() => expect(calls).toContain("POST /api/v1/operations/metadata.rebuild/run"));
    expect(screen.queryByRole("dialog")).toBeNull();

    const apply = row("全量生成 STRM（写入）");
    expect(within(apply).queryByText("会改动文件")).toBeNull();
    expect(within(apply).getByText(/保留其他工具的文件/)).toBeVisible();
    fireEvent.click(within(apply).getByRole("button", { name: "写入 STRM" }));
    expect(calls).not.toContain("POST /api/v1/operations/strm.generate.apply/run");
    const dialog = await screen.findByRole("dialog", {name:"全量生成 STRM（写入）"});
    expect(dialog).toHaveTextContent("保留其他工具的文件");
    fireEvent.click(within(dialog).getByRole("button", { name: "确认写入 STRM" }));
    await waitFor(() => expect(calls).toContain("POST /api/v1/operations/strm.generate.apply/run"));
  });

  // 确认框念的是这条作业自己那句说明。整理临时目录会把文件删进回收站，
  // 说明里没有这件事的话，弹出来的框等于什么都没问。
  it("整理临时目录的确认框把「删进回收站」念出来", async () => {
    const calls = renderPage();
    await screen.findByText("整理 115 临时目录");

    fireEvent.click(within(row("整理 115 临时目录")).getByRole("button", { name: "整理并移入回收站" }));
    expect(calls).not.toContain("POST /api/v1/operations/temp.organize/run");
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText(/移入 115 回收站/)).toHaveTextContent("清理对应 STRM/NFO");
    fireEvent.click(dialog.getByRole("button", { name: "确认整理并移入回收站" }));
    await waitFor(() => expect(calls).toContain("POST /api/v1/operations/temp.organize/run"));
  });

  // 前置条件不满足时点了才失败，等于让人替系统试错。置灰之外还要给出路。
  it("Telegram 没登录时那几条置灰，并指向登录的地方", async () => {
    renderPage();
    await screen.findByText("整理 115 临时目录");
    const telegram = within(row("索引最近消息"));
    expect(telegram.getByText("Telegram 未登录")).toBeTruthy();
    expect(telegram.getByRole("button", { name: "立即运行" })).toBeDisabled();
    expect(telegram.getByRole("link", { name: "去登录" }).getAttribute("href"))
      .toBe("/system/config/telegram?return=maintenance&operation=telegram.index.recent");
  });

  it("访问码操作不是登录错误，也不会在维护页重复执行", async () => {
    renderPage();
    await screen.findByText("访问码回填");
    for (const [title, id] of [["访问码回填", "telegram.accesscode.backfill"], ["访问码对账", "telegram.accesscode.reconcile"]]) {
      const target = within(row(title));
      expect(target.queryByRole("link", { name: "去登录" })).toBeNull();
      expect(target.queryByRole("button", { name: "立即运行" })).toBeNull();
      expect(target.getByRole("link", { name: "去处理" })).toHaveAttribute("href", `/system/config/channels?return=maintenance&operation=${id}`);
    }
  });

  // 孤儿清单是报表不是作业，以前混在任务中心的作业菜单里。
  it("计划与维护仍能打开 STRM 孤儿清单", async () => {
    renderPage();
    await screen.findByText("整理 115 临时目录");
    expect(screen.queryByRole("heading", { name: "STRM 孤儿清单" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "STRM 孤儿清单" }));
    expect(await screen.findByText(/目录尚未核实/)).toBeTruthy();
  });
});

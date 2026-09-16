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
  resourcePrewarmScope: "subscriptions",
  organizeDedupeRule: "quality",
  jobRetentionDays: 30,
  taskEventRetentionDays: 0,
  logBufferSize: 2000,
};

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderRetentionTab(settings: Record<string, unknown> = baseSettings) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const path = String(input).split("?")[0];
    if (path === "/api/v1/settings") return response(settings);
    if (path === "/api/v1/drives") return response([]);
    return response({ status: "ok" });
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/config?tab=retention"]}>
        <RuntimeSettings tab="retention" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return fetchMock;
}

describe("数据保留", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  // 当前值必须用和前端兜底不同的数：读接口曾漏掉这三项，页面退回兜底值，
  // 生产上 30 天的时间线显示成了「永久保留」，而用默认值的夹具照样是绿的。
  it("三档保留期各自的选项与当前值", async () => {
    renderRetentionTab({
      ...baseSettings,
      jobRetentionDays: 90,
      taskEventRetentionDays: 30,
      logBufferSize: 5000,
    });
    const job = await screen.findByLabelText("作业记录保留期");
    const events = screen.getByLabelText("任务时间线保留期");
    const logs = screen.getByLabelText("日志缓冲条数");

    const values = (node: HTMLElement) =>
      Array.from(node.querySelectorAll("option")).map((option) => option.value);
    expect(values(job)).toEqual(["10", "30", "90", "365", "0"]);
    expect(values(events)).toEqual(["30", "90", "365", "0"]);
    expect(values(logs)).toEqual(["500", "2000", "5000", "10000"]);

    expect(job).toHaveValue("90");
    expect(events).toHaveValue("30");
    expect(logs).toHaveValue("5000");
  });

  // 0 天不是「立刻删光」，界面上必须写成「永久保留」，否则这一项非常危险。
  it("0 在界面上叫「永久保留」", async () => {
    renderRetentionTab();
    const job = await screen.findByLabelText("作业记录保留期");
    const forever = Array.from(job.querySelectorAll("option"))
      .find((option) => option.value === "0");
    expect(forever?.textContent).toBe("永久保留");
    expect(Array.from(job.querySelectorAll("option"))
      .find((option) => option.value === "365")?.textContent).toBe("1 年");
  });

  it("改动以数字提交，不是下拉里的字符串", async () => {
    const fetchMock = renderRetentionTab();
    fireEvent.change(await screen.findByLabelText("作业记录保留期"), {
      target: { value: "365" },
    });
    fireEvent.change(screen.getByLabelText("任务时间线保留期"), {
      target: { value: "90" },
    });
    fireEvent.click(screen.getByRole("button", { name: /保存设置/ }));

    await waitFor(() => {
      const saved = fetchMock.mock.calls.find(([, init]) => (init as RequestInit)?.method === "PATCH");
      expect(saved).toBeTruthy();
      expect(JSON.parse(String((saved![1] as RequestInit).body))).toEqual({
        jobRetentionDays: 365,
        taskEventRetentionDays: 90,
      });
    });
  });

  it("改回原值就不算改动，保存按钮回到灰的", async () => {
    renderRetentionTab();
    const logs = await screen.findByLabelText("日志缓冲条数");
    const save = screen.getByRole("button", { name: /保存设置/ });
    expect(save).toBeDisabled();

    fireEvent.change(logs, { target: { value: "5000" } });
    expect(save).not.toBeDisabled();
    // 字符串 "2000" 和数字 2000 不相等，转换要真的发生，否则这里会一直亮着。
    fireEvent.change(logs, { target: { value: "2000" } });
    expect(save).toBeDisabled();
  });
});

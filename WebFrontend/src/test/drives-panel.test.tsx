import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Drives } from "../features/system/config/Pan115Panel";

const drive = {
  id: "d1",
  name: "我的115网盘",
  loginApp: "android",
  cookieConfigured: true,
  capabilities: { account: "ok", files: "ok", folders: "ok", receiveHistory: "ok" },
};

function response(payload: unknown) {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderPanel(drives: unknown[], mode?: string) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path === "/api/v1/system/connections") return response({driveManagementMode:mode,pan115:[]});
    if (path === "/api/v1/drives") return response(drives);
    if (path === "/api/v1/drives/115/risk-status") return response([]);
    return response({});
  }));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={["/config?tab=115"]}>
        <Drives />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("115 网盘面板", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("部署管理模式不展示无法完成的扫码、测试与删除，未实测不报正常", async () => {
    renderPanel([{...drive, capabilities:{account:"unknown"}, credentialValid:null}], "deployment");
    expect(await screen.findByText("未验证")).toBeVisible();
    expect(screen.getByText(/在部署配置中管理/)).toBeVisible();
    for (const name of ["添加网盘","检查能力","重新扫码","更多操作：我的115网盘"]) {
      expect(screen.queryByRole("button",{name})).toBeNull();
    }
  });
  it("添加表单收在弹窗里，不常驻页面", async () => {
    renderPanel([drive]);
    expect(await screen.findByText("我的115网盘")).toBeInTheDocument();

    expect(screen.queryByRole("dialog", { name: "添加 115 网盘" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "添加网盘" }));
    expect(screen.getByRole("dialog", { name: "添加 115 网盘" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    expect(screen.queryByRole("dialog", { name: "添加 115 网盘" })).not.toBeInTheDocument();
  });

  it("转存测试用弹窗表单，不再连着弹两次 prompt", async () => {
    const prompt = vi.fn();
    vi.stubGlobal("prompt", prompt);
    renderPanel([drive]);
    expect(await screen.findByText("我的115网盘")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "更多操作：我的115网盘" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "转存/离线测试" }));

    expect(prompt).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "我的115网盘 · 转存/离线测试" })).toBeInTheDocument();
    // 两个值同时可见可改，都填齐了才让提交。
    const submit = screen.getByRole("button", { name: "提交测试" });
    expect(submit).toBeDisabled();
    fireEvent.change(screen.getByLabelText("分享 / ed2k / magnet 链接"), { target: { value: "https://115.com/s/abc" } });
    expect(submit).toBeDisabled();
    fireEvent.change(screen.getByLabelText("目标目录 ID"), { target: { value: "12345" } });
    expect(submit).toBeEnabled();
  });

  it("部分待检标清能力项目；凭证失效时直接重新扫码且不再测试账号", async () => {
    renderPanel([{ ...drive, capabilities: { ...drive.capabilities, shareReceive: "unknown" } }]);
    expect(await screen.findByText("部分能力待检查")).toBeVisible();
    expect(screen.getByText(/分享接收/)).not.toBeVisible();
    fireEvent.click(screen.getByText("连接详情"));
    expect(screen.getByText(/分享接收/)).toBeVisible();
    cleanup();
    renderPanel([{ ...drive, credentialValid: false }]);
    expect(await screen.findByText("凭证失效")).toBeVisible();
    expect(screen.getByRole("button", {name:"重新扫码"})).toBeVisible();
    expect(screen.getByRole("button", {name:"检查能力"})).toBeDisabled();
  });

  it("没有网盘时依然能找到添加入口", async () => {
    renderPanel([]);
    expect(await screen.findByText("暂无网盘")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "添加网盘" })).toBeInTheDocument();
  });

  it("日常操作留在行内，危险操作收进更多菜单", async () => {
    renderPanel([drive]);
    expect(await screen.findByText("我的115网盘")).toBeInTheDocument();

    ["检查能力"].forEach((label) => {
      expect(screen.getByRole("button", { name: label })).toBeInTheDocument();
    });
    expect(screen.queryByRole("button", { name: "删除" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "转存/离线测试" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "更多操作：我的115网盘" }));
    expect(screen.getByRole("menuitem", { name: "转存/离线测试" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "删除" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "测试账号" })).toBeInTheDocument();
  });

  it("凭证未配置时转存测试不可用", async () => {
    renderPanel([{ ...drive, cookieConfigured: false }]);
    expect(await screen.findByText("我的115网盘")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "更多操作：我的115网盘" }));
    expect(screen.getByRole("menuitem", { name: "转存/离线测试" })).toBeDisabled();
    expect(screen.getByRole("menuitem", { name: "删除" })).toBeEnabled();
  });

  it("网盘行把操作放在自己的一行里，不和身份信息抢宽度", async () => {
    renderPanel([drive]);
    const row = (await screen.findByText("我的115网盘")).closest("article");

    expect(row).toHaveClass("drive-row");
    expect(row?.querySelector(".drive-actions")).toContainElement(
      screen.getByRole("button", { name: "检查能力" }),
    );
    fireEvent.click(screen.getByText("更换登录"));
    expect(row?.querySelector(".drive-credential")).toContainElement(
      screen.getByRole("button", { name: "重新扫码" }),
    );
  });
});

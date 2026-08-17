/// <reference types="vite/client" />

import { createElement } from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { PageHeader } from "../components/UI";

const visibleSource = Object.values(
  import.meta.glob<string>(
    [
      "../components/AppShell.tsx",
      "../components/UI.tsx",
      "../contexts/AuthContext.tsx",
      "../contexts/JobTrackerContext.tsx",
      "../pages/*.tsx",
    ],
    { eager: true, query: "?raw", import: "default" },
  ),
).join("\n");

describe("界面文案", () => {
  it("页头只显示标题与必要操作", () => {
    render(
      createElement(PageHeader, {
        title: "媒体库",
        actions: createElement("button", null, "同步"),
      }),
    );

    const header = screen.getByRole("banner");
    expect(header).toHaveTextContent("媒体库同步");
    expect(header.querySelectorAll("p, small")).toHaveLength(0);
  });

  it("不保留装饰英文和已被任务浮窗承接的长提示", () => {
    expect(visibleSource).not.toMatch(/eyebrow=|description=/);
    [
      "AUTOMATION CONSOLE",
      "MEDIA AUTOMATION",
      "PANSOU RESOURCE REFRESH",
      "115 ACCOUNTS",
      "INTERNAL SERVICES",
      "可在右下角查看进度",
      "刷新仅重新匹配已入库的结构化资源",
      "不会请求 PanSou、Telegram 或 115",
      "不会发起 115、PanSou 或自动转存请求",
    ].forEach((text) => expect(visibleSource).not.toContain(text));
  });

  it("导航和状态使用统一中文显示名称", () => {
    expect(visibleSource).toContain("网络资源库");
    expect(visibleSource).toContain("配置中心");
    expect(visibleSource).toContain("运行日志");
    expect(visibleSource).not.toContain('title="集成管理"');
    expect(visibleSource).not.toContain('title="系统设置"');
  });
});

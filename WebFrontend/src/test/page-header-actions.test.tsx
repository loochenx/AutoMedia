import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PageHeader, type HeaderAction } from "../shared/ui";

function viewport(narrow: boolean) {
  vi.stubGlobal("matchMedia", vi.fn((query: string) => ({
    matches: narrow,
    media: query,
    onchange: null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })));
}

const noop = () => {};

const actions: HeaderAction[] = [
  { key: "reconcile", label: "立即核对", onSelect: noop },
  { key: "prewarm", label: "强制预热资源", onSelect: noop },
  { key: "restart", label: "重新执行订阅", primary: true, onSelect: noop },
  { key: "archive", label: "归档", danger: true, overflow: true, onSelect: noop },
];

function menuLabels() {
  fireEvent.click(screen.getByRole("button", { name: "更多操作" }));
  return screen.getAllByRole("menuitem").map((item) => item.textContent);
}

// 手机上四个按钮平分 390pt，每个都读不完自己的名字。这条规则写在 PageHeader
// 里，各页只管交出一份操作清单——所以这里断的是那一份清单被怎么摆开。
describe("页头操作的折叠规则", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("宽屏摊开全部操作，只有 overflow 的收在更多里", () => {
    viewport(false);
    render(<PageHeader title="订阅详情" actions={actions} />);

    ["立即核对", "强制预热资源", "重新执行订阅"].forEach((label) => {
      expect(screen.getByRole("button", { name: label })).toBeInTheDocument();
    });
    expect(menuLabels()).toEqual(["归档"]);
    expect(screen.getByRole("menuitem", { name: "归档" })).toHaveAttribute("data-variant", "destructive");
  });

  it("窄屏只留主操作，其余按原顺序进更多", () => {
    viewport(true);
    render(<PageHeader title="订阅详情" actions={actions} />);

    expect(screen.getByRole("button", { name: "重新执行订阅" })).toHaveAttribute("data-variant", "default");
    expect(screen.queryByRole("button", { name: "立即核对" })).toBeNull();
    // 菜单里的先后和宽屏上一致：换个屏幕不该重新找一遍。
    expect(menuLabels()).toEqual(["立即核对", "强制预热资源", "归档"]);
  });

  it("没人自称主操作时，留下最后一个", () => {
    viewport(true);
    render(<PageHeader title="任务中心" actions={[
      { key: "one", label: "清空已完成", onSelect: noop },
      { key: "two", label: "清除失败记录", onSelect: noop },
    ]} />);

    expect(screen.getByRole("button", { name: "清除失败记录" })).toBeInTheDocument();
    expect(menuLabels()).toEqual(["清空已完成"]);
  });

  it("只有一个操作时不多长一个空菜单", () => {
    viewport(true);
    render(<PageHeader title="资源详情" actions={[
      { key: "copy", label: "复制链接", onSelect: noop },
    ]} />);

    expect(screen.getByRole("button", { name: "复制链接" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "更多操作" })).toBeNull();
  });
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppShell } from "../components/AppShell";
import { Empty, PageHeader, Stat } from "../components/UI";

vi.mock("../contexts/AuthContext", () => ({
  useAuth: () => ({ logout: vi.fn() }),
}));
vi.mock("../components/ConnectionAlert", () => ({
  ConnectionAlert: () => null,
}));

function renderShell() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/dashboard"]}>
        <AppShell><p>页面内容</p></AppShell>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(cleanup);

describe("页面标题", () => {
  it("页头把标题同步到浏览器标签", () => {
    render(<PageHeader title="资源检索" />);
    expect(document.title).toBe("资源检索 · MediaAuto");

    cleanup();
    render(<PageHeader title="计划与维护" />);
    expect(document.title).toBe("计划与维护 · MediaAuto");
  });
});

describe("空状态", () => {
  it("在状态之外给出下一步", () => {
    render(<Empty hint="加一条计划后会自动检索。">暂无自动化计划</Empty>);

    expect(screen.getByText("暂无自动化计划")).toBeInTheDocument();
    expect(screen.getByText("加一条计划后会自动检索。")).toBeInTheDocument();
  });

  it("不带提示时只有状态一行", () => {
    const { container } = render(<Empty>暂无日志</Empty>);
    expect(container.querySelectorAll(".empty-hint")).toHaveLength(0);
  });
});

describe("统计卡片", () => {
  it("图标只是给眼睛找位置用的，读屏时不出声", () => {
    const { container } = render(
      <Stat label="失败" value={3} tone="danger" icon={<svg data-testid="mark" />} />,
    );

    expect(container.querySelector(".stat-icon")).toHaveAttribute("aria-hidden", "true");
    // 卡片读出来仍然只有标签和数字，没有多一个说不清的图形。
    expect(container.querySelector(".stat")).toHaveTextContent("失败3");
  });

  it("不给图标就不留位置", () => {
    const { container } = render(<Stat label="订阅" value={0} />);
    expect(container.querySelector(".stat-icon")).toBeNull();
  });
});

describe("侧栏折叠", () => {
  // Node 25 ships its own localStorage global that jsdom does not replace, so
  // the suite supplies a working one rather than relying on the environment.
  beforeEach(() => {
    const store = new Map<string, string>();
    vi.stubGlobal("localStorage", {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => void store.set(key, value),
    });
  });
  afterEach(() => vi.unstubAllGlobals());

  it("折叠状态写进本地存储，重新挂载后仍然生效", () => {
    const { container, unmount } = renderShell();
    expect(container.querySelector(".app-shell.sidebar-collapsed")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "收起侧栏" }));
    expect(container.querySelector(".app-shell.sidebar-collapsed")).not.toBeNull();
    expect(window.localStorage.getItem("mediaauto.sidebarCollapsed.v1")).toBe("true");

    unmount();
    const second = renderShell();
    expect(second.container.querySelector(".app-shell.sidebar-collapsed")).not.toBeNull();
    expect(screen.getByRole("button", { name: "展开侧栏" })).toBeInTheDocument();
  });

  it("导航项即使收起也留有可读名称", () => {
    renderShell();
    // The collapsed rail hides the label with CSS, so the accessible name has
    // to come from the title attribute rather than the text node.
    expect(screen.getByRole("link", { name: "资源检索" })).toHaveAttribute(
      "title",
      "资源检索",
    );
  });
});

describe("移动端更多抽屉", () => {
  function openDrawer() {
    const trigger = screen.getByRole("button", { name: "更多导航" });
    fireEvent.click(trigger);
    return trigger;
  }

  it("触发按钮报告展开状态，抽屉是一个有名字的对话框", () => {
    renderShell();
    const trigger = screen.getByRole("button", { name: "更多导航" });
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("dialog", { name: "更多导航" })).toHaveFocus();
  });

  it("Escape 关掉抽屉，并把焦点还给触发按钮", () => {
    renderShell();
    const trigger = openDrawer();

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(trigger).toHaveFocus();
  });

  it("点遮罩关闭，点卡片本身不关", () => {
    const { container } = renderShell();
    openDrawer();

    fireEvent.click(screen.getByRole("dialog"));
    expect(screen.queryByRole("dialog")).not.toBeNull();

    fireEvent.click(container.querySelector(".mobile-more") as HTMLElement);
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("移动端底栏", () => {
  it("底栏 5 格，标签与侧栏同一份", () => {
    const { container } = renderShell();
    const bar = container.querySelector(".mobile-nav") as HTMLElement;

    expect([...bar.children].map((cell) => cell.textContent)).toEqual([
      "首页", "订阅", "媒体库", "任务中心", "更多",
    ]);

    // 底栏曾经自己抄一份标签，于是同一个页面在两处不同名。现在它只写路径，
    // 名字从侧栏取——这条断言盯的就是那份派生关系：底栏每一格的名字，必须
    // 能在侧栏里按同一个 href 原样找到。
    const sidebar = container.querySelector(".sidebar nav") as HTMLElement;
    for (const link of [...bar.querySelectorAll("a")]) {
      const href = link.getAttribute("href");
      expect(sidebar.querySelector(`a[href="${href}"]`)?.textContent).toBe(link.textContent);
    }
  });
});

describe("侧栏分组", () => {
  it("计划与维护归到运行组，配置组只剩配置中心", () => {
    renderShell();

    const run = screen.getByText("运行").closest("section");
    const config = screen.getByText("配置").closest("section");
    expect(run?.textContent).toContain("计划与维护");
    expect(run?.textContent).toContain("任务中心");
    expect(config?.textContent).toBe("配置配置中心");
  });

  it("资源检索是排障工具，跟着运行组走而不是摆在媒体库旁边", () => {
    renderShell();

    const media = screen.getByText("媒体").closest("section");
    const run = screen.getByText("运行").closest("section");
    expect(media?.textContent).toBe("媒体订阅媒体库");
    expect(run?.textContent).toContain("资源检索");
  });
});

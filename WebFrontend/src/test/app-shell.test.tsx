import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppShell } from "../app/shell/AppShell";
import { Empty, PageHeader, Stat } from "../shared/ui";

vi.mock("../features/auth/AuthContext", () => ({
  useAuth: () => ({ logout: vi.fn() }),
}));
vi.mock("../app/shell/ConnectionAlert", () => ({
  ConnectionAlert: () => null,
}));

function renderShell(path = "/library") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[path]}>
        <AppShell><p>页面内容</p></AppShell>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(cleanup);

describe("页面标题", () => {
  it("页头把标题同步到浏览器标签", () => {
    render(<PageHeader title="资源检索" />);
    expect(document.title).toBe("资源检索 · AutoMedia");

    cleanup();
    render(<PageHeader title="计划与维护" />);
    expect(document.title).toBe("计划与维护 · AutoMedia");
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
    expect(window.localStorage.getItem("automedia.sidebarCollapsed.v1")).toBe("true");

    unmount();
    const second = renderShell();
    expect(second.container.querySelector(".app-shell.sidebar-collapsed")).not.toBeNull();
    expect(screen.getByRole("button", { name: "展开侧栏" })).toBeInTheDocument();
  });

  it("导航项即使收起也留有可读名称", () => {
    renderShell();
    // The collapsed rail hides the label with CSS, so the accessible name has
    // to come from the title attribute rather than the text node.
    expect(within(screen.getByRole("navigation", { name: "主导航" })).getByRole("link", { name: "资源" })).toHaveAttribute("title", "资源");
  });
});

describe("主导航", () => {
  it("桌面和移动端共用五个入口，通知位于顶栏", () => {
    const { container } = renderShell();
    const desktop = screen.getByRole("navigation", { name: "主导航" });
    const mobile = screen.getByRole("navigation", { name: "底部导航" });
    const links = (navigation: HTMLElement) => within(navigation).getAllByRole("link").map(link => [link.textContent, link.getAttribute("href")]);
    expect(links(desktop)).toEqual([
      ["媒体库", "/library"], ["订阅", "/subscriptions"], ["资源", "/resources"],
      ["任务", "/jobs"], ["系统", "/system/status"],
    ]);
    expect(links(mobile)).toEqual(links(desktop));
    expect(within(container.querySelector(".app-topbar") as HTMLElement).getByRole("button", { name: "通知" })).toBeInTheDocument();
  });

  it.each([["/config?tab=paths", "系统"], ["/maintenance", "系统"], ["/manage/updates", "系统"], ["/library/import/history/run", "媒体库"], ["/resources/a", "资源"]])(
    "%s 在两端标记所属模块", (path, label) => {
      renderShell(path);
      for (const name of ["主导航", "底部导航"]) {
        const current = within(screen.getByRole("navigation", { name })).getAllByRole("link", { current: "page" });
        expect(current.map(link => link.textContent)).toEqual([label]);
      }
    },
  );
});

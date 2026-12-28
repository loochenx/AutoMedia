import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Dialog, MoreMenu, SecondaryActions } from "../shared/ui";

afterEach(cleanup);

describe("Dialog", () => {
  it("挂载即以模态方式打开", () => {
    render(<Dialog title="为 S02E06 选择资源" onClose={vi.fn()}><p>内容</p></Dialog>);

    const dialog = screen.getByRole("dialog", { name: "为 S02E06 选择资源" });
    expect(dialog).toHaveAttribute("open");
    expect(screen.getByRole("heading", { name: "为 S02E06 选择资源" })).toBeInTheDocument();
  });

  it("关闭按钮触发 onClose", () => {
    const onClose = vi.fn();
    render(<Dialog title="标题" onClose={onClose}><p>内容</p></Dialog>);

    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("点遮罩关闭，点内容不关闭", () => {
    const onClose = vi.fn();
    render(<Dialog title="标题" onClose={onClose}><p>内容</p></Dialog>);

    // A backdrop click reports the dialog itself as the target; a click on the
    // content reports one of the children and must not close anything.
    fireEvent.click(screen.getByText("内容"));
    expect(onClose).not.toHaveBeenCalled();

    fireEvent.pointerDown(screen.getByText("内容"));
    fireEvent.click(screen.getByRole("dialog"), { detail: 1 });
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.pointerDown(screen.getByRole("dialog"));
    fireEvent.click(screen.getByRole("dialog"), { detail: 1 });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe("MoreMenu", () => {
  const items = [
    { key: "a", label: "归档", danger: true, onSelect: vi.fn() },
    { key: "b", label: "导出", onSelect: vi.fn() },
  ];

  it("默认收起，展开后选中即关闭", () => {
    render(<MoreMenu items={items} />);

    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    const trigger = screen.getByRole("button", { name: "更多操作" });
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole("menuitem", { name: "归档" }));

    expect(items[0].onSelect).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  });

  it("Escape 关闭并把焦点交还给触发按钮", () => {
    render(<MoreMenu items={items} />);
    const trigger = screen.getByRole("button", { name: "更多操作" });

    fireEvent.click(trigger);
    expect(screen.getByRole("menuitem", { name: "归档" })).toHaveFocus();

    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it("方向键在菜单项之间循环", () => {
    render(<MoreMenu items={items} />);
    fireEvent.click(screen.getByRole("button", { name: "更多操作" }));

    const [first, second] = screen.getAllByRole("menuitem");
    fireEvent.keyDown(first, { key: "ArrowDown" });
    expect(second).toHaveFocus();
    fireEvent.keyDown(second, { key: "ArrowDown" });
    expect(first).toHaveFocus();
    fireEvent.keyDown(first, { key: "ArrowUp" });
    expect(second).toHaveFocus();
  });

  it("停用项不可点击，也不参与方向键循环", () => {
    const withDisabled = [
      { key: "a", label: "转存测试", disabled: true, onSelect: vi.fn() },
      { key: "b", label: "导出", onSelect: vi.fn() },
      { key: "c", label: "删除", danger: true, onSelect: vi.fn() },
    ];
    render(<MoreMenu items={withDisabled} />);
    fireEvent.click(screen.getByRole("button", { name: "更多操作" }));

    expect(screen.getByRole("menuitem", { name: "转存测试" })).toBeDisabled();
    // 打开时焦点要落在第一个可用项上，停用项拿不到焦点。
    const exportItem = screen.getByRole("menuitem", { name: "导出" });
    expect(exportItem).toHaveFocus();

    fireEvent.keyDown(exportItem, { key: "ArrowDown" });
    expect(screen.getByRole("menuitem", { name: "删除" })).toHaveFocus();
    fireEvent.keyDown(screen.getByRole("menuitem", { name: "删除" }), { key: "ArrowDown" });
    expect(exportItem).toHaveFocus();
  });

  it("点击菜单之外收起", () => {
    render(<><MoreMenu items={items} /><button>别处</button></>);

    fireEvent.click(screen.getByRole("button", { name: "更多操作" }));
    expect(screen.getByRole("menu")).toBeInTheDocument();

    fireEvent.mouseDown(screen.getByRole("button", { name: "别处" }));
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  });
});

it("次操作从一个变成多个时，明确的单按钮才切为菜单", () => {
  const a={key:"r",label:"刷新记录",onSelect:vi.fn()};
  const b={key:"c",label:"取消任务",onSelect:vi.fn()};
  const {rerender}=render(<SecondaryActions items={[a]}/>);
  const single=screen.getByRole("button",{name:"刷新记录"});
  expect(single).toHaveAttribute("data-variant","outline");
  expect(screen.queryByRole("menu")).toBeNull();
  rerender(<SecondaryActions items={[a,b]}/>);
  fireEvent.click(screen.getByRole("button",{name:"更多操作"}));
  expect(screen.getAllByRole("menuitem")).toHaveLength(2);
  fireEvent.keyDown(screen.getByRole("menu"),{key:"Escape"});
  expect(a.onSelect).not.toHaveBeenCalled();expect(b.onSelect).not.toHaveBeenCalled();
});

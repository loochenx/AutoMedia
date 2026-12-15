import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { OffsetPager } from "../components/UI";
import { useVisiblePollInterval } from "../hooks";

function PollProbe({ ms, enabled = true }: { ms: number; enabled?: boolean }) {
  const interval = useVisiblePollInterval(ms, enabled);
  return <output>{String(interval)}</output>;
}

describe("OffsetPager", () => {
  afterEach(() => { cleanup(); });

  it("仅有一页时不渲染分页条", () => {
    const { container } = render(<OffsetPager offset={0} limit={30} total={12} onChange={() => {}} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("按总数显示页码并在首页/末页禁用越界按钮", () => {
    const onChange = vi.fn();
    const { rerender } = render(<OffsetPager offset={0} limit={30} total={65} onChange={onChange} />);

    expect(screen.getByText("第 1 / 3 页 · 共 65 条")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "上一页" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    expect(onChange).toHaveBeenCalledWith(30);

    rerender(<OffsetPager offset={60} limit={30} total={65} onChange={onChange} />);
    expect(screen.getByText("第 3 / 3 页 · 共 65 条")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "上一页" }));
    expect(onChange).toHaveBeenCalledWith(30);
  });

  it.each([[0, 0], [47, 30]])("数据缩到 %s 条时可以一键回到有结果的页", (total, lastOffset) => {
    const onChange = vi.fn();
    render(<OffsetPager offset={90} limit={30} total={total} onChange={onChange} />);
    expect(screen.queryByText(/第 4 \/ /)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: total ? "返回最后一页" : "返回第一页" }));
    expect(onChange).toHaveBeenCalledOnce();
    expect(onChange).toHaveBeenCalledWith(lastOffset);
  });

  it("支持未知总数的 hasNext 分页模式", () => {
    const onChange = vi.fn();
    render(<OffsetPager offset={25} limit={25} hasNext={false} onChange={onChange} />);

    expect(screen.getByText("第 2 页")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "上一页" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
  });
});

describe("useVisiblePollInterval", () => {
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  it("页面隐藏时暂停轮询，切回前台恢复", () => {
    let hidden = false;
    vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);

    render(<PollProbe ms={5000} />);
    expect(screen.getByRole("status")).toHaveTextContent("5000");

    hidden = true;
    act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(screen.getByRole("status")).toHaveTextContent("false");

    hidden = false;
    act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(screen.getByRole("status")).toHaveTextContent("5000");
  });

  it("禁用时恒返回 false", () => {
    render(<PollProbe ms={5000} enabled={false} />);
    expect(screen.getByRole("status")).toHaveTextContent("false");
  });
});

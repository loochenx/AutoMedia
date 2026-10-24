import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { MemoryRouter, useLocation } from "react-router-dom";
import { useFilters } from "../hooks";
import { FilterBar } from "../components/UI";

type Change = [key: string, value: string];

function filters(values: Record<string, string>, onChange: (change: Change) => void) {
  return [
    { key: "a", label: "网盘类型", value: values.a || "", onChange: (value: string) => onChange(["a", value]), options: [["", "全部网盘"], ["115", "115 网盘"]] as Array<[string, string]> },
    { key: "b", label: "传输类型", value: values.b || "", onChange: (value: string) => onChange(["b", value]), options: [["", "全部类型"], ["share", "115 分享"]] as Array<[string, string]> },
    { key: "c", label: "资源来源", value: values.c || "", onChange: (value: string) => onChange(["c", value]), options: [["", "全部来源"], ["pansou", "PanSou"]] as Array<[string, string]> },
    { key: "d", label: "链接状态", value: values.d || "", onChange: (value: string) => onChange(["d", value]), options: [["", "全部状态"], ["ok", "可用"]] as Array<[string, string]> },
  ];
}

describe("筛选条", () => {
  afterEach(cleanup);

  it("三个以内的次级筛选直接摆在条上", () => {
    const noop = () => {};
    render(<FilterBar filters={filters({}, noop).slice(0, 3)} />);

    expect(screen.getAllByRole("combobox")).toHaveLength(3);
    expect(screen.queryByRole("button", { name: /更多筛选/ })).toBeNull();
  });

  // 资源库那四个下拉在平板上排不下。与其给它单开一条断点规则，不如收起来。
  it("超过三个就折进「更多筛选」，收起时下拉不在页面上", () => {
    const noop = () => {};
    render(<FilterBar filters={filters({}, noop)} />);

    expect(screen.queryByRole("combobox")).toBeNull();
    const button = screen.getByRole("button", { name: "更多筛选" });
    fireEvent.click(button);
    expect(within(screen.getByRole("group", { name: "更多筛选" })).getAllByRole("combobox")).toHaveLength(4);
    expect(button).toHaveAttribute("aria-expanded", "true");
  });

  // 收起来的条件要是看不出在起作用，下一次搜不到东西时没人想得起这里压着四个筛选。
  it("按钮上带着「几条在生效」，清空只动生效的那几条", () => {
    const changes: Change[] = [];
    render(<FilterBar filters={filters({ b: "share", d: "ok" }, (change) => changes.push(change))} />);

    fireEvent.click(screen.getByRole("button", { name: "更多筛选（2）" }));
    fireEvent.click(screen.getByRole("button", { name: "清空筛选" }));
    expect(changes).toEqual([["b", ""], ["d", ""]]);
  });

  it("一条都没生效时清空按钮是灰的", () => {
    render(<FilterBar filters={filters({}, () => {})} />);

    fireEvent.click(screen.getByRole("button", { name: "更多筛选" }));
    expect(screen.getByRole("button", { name: "清空筛选" })).toBeDisabled();
  });

  it("Escape 收起面板并把焦点还给按钮", () => {
    render(<FilterBar filters={filters({}, () => {})} />);

    const button = screen.getByRole("button", { name: "更多筛选" });
    fireEvent.click(button);
    fireEvent.keyDown(screen.getByRole("group", { name: "更多筛选" }), { key: "Escape" });
    expect(screen.queryByRole("group", { name: "更多筛选" })).toBeNull();
    expect(document.activeElement).toBe(button);
  });

  it("搜索框与主筛选永远露在外面", () => {
    const onChange = vi.fn();
    render(
      <FilterBar
        search={{ value: "九门", placeholder: "标题或分享链接", onChange }}
        filters={filters({}, () => {})}
      >
        <button type="button">全部类型</button>
      </FilterBar>,
    );

    const input = screen.getByPlaceholderText("标题或分享链接");
    expect(input).toHaveValue("九门");
    fireEvent.change(input, { target: { value: "斩神" } });
    expect(onChange).toHaveBeenCalledWith("斩神");
    expect(screen.getByRole("button", { name: "全部类型" })).toBeInTheDocument();
  });
});

function MultipleFilters() {
  const [values, update] = useFilters({ cloudType: "", provider: "" });
  const location = useLocation();
  return <><button onClick={() => { update("cloudType", "115"); update("provider", "telegram"); }}>同时应用两个筛选</button><p data-testid="filter-location">{location.search}</p><p>{values.cloudType} {values.provider}</p></>;
}

it("一次应用多个筛选保留全部条件及原关键词", () => {
  render(<MemoryRouter initialEntries={["/resources?query=九门&cursor=old"]}><MultipleFilters /></MemoryRouter>);
  fireEvent.click(screen.getByRole("button", { name: "同时应用两个筛选" }));
  const params = new URLSearchParams(screen.getByTestId("filter-location").textContent || "");
  expect(params.get("cloudType")).toBe("115");
  expect(params.get("provider")).toBe("telegram");
  expect(params.get("query")).toBe("九门");
  expect(params.has("cursor")).toBe(false);
});

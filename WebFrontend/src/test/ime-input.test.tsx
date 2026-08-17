import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ImeInput } from "../components/UI";

describe("中文输入法搜索输入框", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("组合输入期间不提交半成品，结束后提交最终中文", () => {
    const onChange = vi.fn();
    render(<ImeInput aria-label="搜索" value="" onChange={onChange} />);
    const input = screen.getByRole("textbox", { name: "搜索" });

    fireEvent.compositionStart(input);
    fireEvent.change(input, { target: { value: "ni" } });
    expect(input).toHaveValue("ni");
    expect(onChange).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: "你" } });
    fireEvent.compositionEnd(input);
    expect(input).toHaveValue("你");
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange.mock.calls[0][0].target.value).toBe("你");
  });

  it("普通键盘输入仍即时提交", () => {
    const onChange = vi.fn();
    render(<ImeInput aria-label="搜索" value="" onChange={onChange} />);
    const input = screen.getByRole("textbox", { name: "搜索" });
    fireEvent.change(input, { target: { value: "abc" } });
    expect(onChange).toHaveBeenCalledTimes(1);
  });
});

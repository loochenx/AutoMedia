/// <reference types="vite/client" />

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useConfirm } from "../components/UI";

const source = Object.entries(
  import.meta.glob<string>(
    ["../components/*.tsx", "../pages/*.tsx", "../contexts/*.tsx"],
    { eager: true, query: "?raw", import: "default" },
  ),
);

function Harness({ onConfirm }: { onConfirm: () => void }) {
  const confirmation = useConfirm();
  return (
    <>
      <button onClick={() => confirmation.ask({
        title: "删除记录",
        message: "将永久删除 3 条记录。",
        confirmLabel: "确认删除",
        onConfirm,
      })}>
        删除
      </button>
      {confirmation.element}
    </>
  );
}

describe("页内确认", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  // 原生 confirm 在部分浏览器里不弹窗、直接返回 false，处理函数在第一行就
  // return，按钮看上去像点了没反应。不可撤销的操作不能挂在这上面。
  it("界面代码里没有原生 confirm", () => {
    const offenders = source
      .filter(([, code]) => /(?<![A-Za-z])confirm\s*\(/.test(code))
      .map(([path]) => path);
    expect(offenders).toEqual([]);
  });

  it("确认之前什么都不做，确认之后才执行", async () => {
    const onConfirm = vi.fn();
    render(<Harness onConfirm={onConfirm} />);

    fireEvent.click(screen.getByRole("button", { name: "删除" }));
    expect(await screen.findByText("将永久删除 3 条记录。")).toBeInTheDocument();
    expect(onConfirm).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "确认删除" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("将永久删除 3 条记录。")).not.toBeInTheDocument();
  });

  it("取消只是把问题收起来", async () => {
    const onConfirm = vi.fn();
    render(<Harness onConfirm={onConfirm} />);

    fireEvent.click(screen.getByRole("button", { name: "删除" }));
    fireEvent.click(await screen.findByRole("button", { name: "取消" }));

    expect(onConfirm).not.toHaveBeenCalled();
    expect(screen.queryByText("将永久删除 3 条记录。")).not.toBeInTheDocument();
  });
});

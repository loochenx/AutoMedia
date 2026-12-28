import { render, screen, fireEvent } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ReadPanelBoundary } from "../shared/components/ReadPanelBoundary";

describe("可选详情面板", () => {
  it("渲染失败不影响主操作；重新读取仅恢复该面板", async () => {
    let readable = false;
    const retry = vi.fn(async () => { readable = true; });
    const mainAction = vi.fn();
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      render(<><button onClick={mainAction}>主页面操作</button>
        <ReadPanelBoundary title="诊断记录" retry={retry} busy={false}>{() => {
          if (!readable) throw new Error("fixture");
          return "已恢复的详情";
        }}</ReadPanelBoundary></>);
      expect(screen.getByRole("alert")).toHaveTextContent("诊断记录暂时无法显示");
      fireEvent.click(screen.getByRole("button", { name: "主页面操作" }));
      expect(mainAction).toHaveBeenCalledOnce();
      fireEvent.click(screen.getByRole("button", { name: "重新读取" }));
      expect(await screen.findByText("已恢复的详情")).toBeVisible();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(retry).toHaveBeenCalledOnce();
    } finally { consoleError.mockRestore(); }
  });
});

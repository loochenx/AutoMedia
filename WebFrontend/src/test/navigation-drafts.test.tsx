import { useRef, useState } from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createMemoryRouter, Link, Outlet, RouterProvider } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NavigationProvider } from "../app/navigation/NavigationContext";
import { useFormDrafts } from "../app/navigation/useFormDrafts";
import { useActionFeedback } from "../hooks";
import { Dialog } from "../shared/ui";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });
function Layout() {
  const root = useRef<HTMLDivElement>(null);
  useFormDrafts(root);
  return <div ref={root}><Link to="/next">去订阅</Link><Outlet /></div>;
}
function Form({ save }: { save: () => Promise<unknown> }) {
  const [text, setText] = useState("原值");
  const action = useActionFeedback();
  return <form onSubmit={event => { event.preventDefault(); void action.run(save, "已保存", { commitDraft: true }); }}>
    <label>地址<input value={text} onChange={event => setText(event.target.value)} /></label>
    <button disabled={action.busy}>保存</button>
  </form>;
}
function mount(save = vi.fn(async () => ({}))) {
  const router = createMemoryRouter([{ element: <NavigationProvider><Layout /></NavigationProvider>, children: [
    { path: "/", element: <Form save={save} /> }, { path: "/next", element: <h1>订阅列表</h1> },
  ] }]);
  render(<RouterProvider router={router} />);
  return router;
}
function edit() {
  const input = screen.getByLabelText("地址");
  fireEvent.focusIn(input);
  fireEvent.change(input, { target: { value: "新值" } });
}
describe("表单离开保护", () => {
  it("继续编辑保留输入，明确放弃后才能离开", async () => {
    mount(); edit();
    fireEvent.click(screen.getByRole("link", { name: "去订阅" }));
    expect(await screen.findByRole("dialog", { name: "有尚未保存的修改" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "继续编辑" }));
    expect(screen.getByLabelText("地址")).toHaveValue("新值");
    fireEvent.click(screen.getByRole("link", { name: "去订阅" }));
    fireEvent.click(await screen.findByRole("button", { name: "放弃修改并离开" }));
    expect(await screen.findByRole("heading", { name: "订阅列表" })).toBeInTheDocument();
  });
  it("保存成功清除离开拦截，失败仍保留草稿", async () => {
    const save = vi.fn().mockRejectedValueOnce(new Error("网络失败")).mockResolvedValue({});
    mount(save); edit();
    const button = screen.getByRole("button", { name: "保存" });
    button.focus(); fireEvent.click(button);
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(screen.getByRole("link", { name: "去订阅" }));
    fireEvent.click(await screen.findByRole("button", { name: "继续编辑" }));
    button.focus(); fireEvent.click(button);
    await waitFor(() => expect(save).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(screen.getByRole("link", { name: "去订阅" }));
    expect(await screen.findByRole("heading", { name: "订阅列表" })).toBeInTheDocument();
  });
  it("弹窗内输入未提交时，关闭需要明确放弃", async () => {
    render(<Dialog title="修改地址" onClose={vi.fn()}><label>地址<input defaultValue="" /></label></Dialog>);
    const input = screen.getByLabelText("地址");
    fireEvent.focusIn(input); fireEvent.change(input, { target: { value: "新地址" } });
    fireEvent.click(screen.getByRole("button", { name: "关闭" }));
    expect(await screen.findByRole("dialog", { name: "放弃尚未保存的修改？" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "继续编辑" }));
    expect(screen.getByLabelText("地址")).toHaveValue("新地址");
  });
});

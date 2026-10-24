import "@testing-library/jest-dom/vitest";
import { configure } from "@testing-library/react";

// findBy*/waitFor 默认只等 1 秒。CI 上 vitest 和别的线并排跑，面板首次挂载连同
// 几个 query 的解析偶尔会超过这一秒——config-panels 的「资源频道」在两个纯后端
// 提交上各红过一次，重跑即绿。放宽到 3 秒：通过的用例一到就返回，不会变慢；
// 仍比 vitest 默认 5 秒的单测超时短，真失败时报的还是找不到哪个元素。
configure({ asyncUtilTimeout: 3000 });

// jsdom ships <dialog> without its modal behaviour: showModal and close are not
// implemented, so a component that opens one on mount throws on render. The
// shim only has to move the `open` flag and fire `close`; the focus trap and
// the backdrop are the real browser's job and are covered by the e2e suite.
if (!HTMLDialogElement.prototype.showModal) {
  HTMLDialogElement.prototype.showModal = function showModal(this: HTMLDialogElement) {
    this.open = true;
  };
  HTMLDialogElement.prototype.show = function show(this: HTMLDialogElement) {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function close(this: HTMLDialogElement, returnValue?: string) {
    if (!this.open) return;
    this.open = false;
    if (returnValue !== undefined) this.returnValue = returnValue;
    this.dispatchEvent(new Event("close"));
  };
}

// Browser layout is verified by Playwright; jsdom has no scroll or resize layout.
window.scrollTo = () => {};
if (!globalThis.ResizeObserver) {
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
}

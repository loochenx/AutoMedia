import "@testing-library/jest-dom/vitest";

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

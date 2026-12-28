import { NativeDialog } from "@/components/ui/native-dialog";
import { Button } from "@/components/ui/button";
import { X } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useFormDrafts } from "../../app/navigation/useFormDrafts";

let overlayCount = 0;
let releaseScroll = () => {};
function lockOverlayScroll() {
  if (overlayCount++ === 0) {
    const y = window.scrollY;
    const previous = document.body.style.cssText;
    document.body.style.position = "fixed";
    document.body.style.top = `-${y}px`;
    document.body.style.width = "100%";
    releaseScroll = () => { document.body.style.cssText = previous; window.scrollTo({ top: y, behavior: "instant" }); };
  }
  let released = false;
  return () => { if (!released) { released = true; if (--overlayCount === 0) releaseScroll(); } };
}

/**
 * A one-off decision that interrupts the page, driven by a native `<dialog>`:
 * the focus trap, Escape and the inert background come from the browser.
 * Closing always goes through `onClose`, whichever way it was triggered.
 */
export function Dialog({
  title,
  actions,
  initialFocus,
  presentation = "fullscreen",
  className,
  pendingExitMessage,
  onClose,
  children,
}: {
  title: string;
  /** 作用于整个弹窗内容的操作，跟标题同排；逐条内容自己的操作不放这儿。 */
  actions?: ReactNode;
  initialFocus?: string;
  presentation?: "fullscreen" | "sheet";
  className?: string;
  pendingExitMessage?: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement | null>(null);
  const pressedBackdrop = useRef(false);
  const { dirty, reset } = useFormDrafts(ref, presentation === "fullscreen");
  const [discard, setDiscard] = useState<"draft" | { pendingMessage: string } | null>(null);
  const pendingExit = typeof discard === "object" ? discard?.pendingMessage : undefined;
  const requestClose = () => {
    if (pendingExitMessage) setDiscard({ pendingMessage: pendingExitMessage });
    else if (dirty) setDiscard("draft");
    else ref.current?.close();
  };

  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    const previous = document.activeElement;
    if (!node.open) node.showModal();
    const unlock = lockOverlayScroll();
    if (initialFocus && !window.matchMedia?.("(pointer: coarse)").matches) node.querySelector<HTMLElement>(initialFocus)?.focus();
    return () => {
      unlock();
      if (previous instanceof HTMLElement && previous !== document.body && previous.isConnected) previous.focus({ preventScroll: true });
    };
  }, [initialFocus]);

  return (
    <NativeDialog
      className={`dialog dialog-${presentation}${className ? ` ${className}` : ""}`}
      ref={ref}
      aria-label={title}
      onClose={onClose}
      onCancel={(event) => { event.preventDefault(); requestClose(); }}
      onKeyDown={(event) => {
        if (event.key !== "Escape" || event.defaultPrevented || event.nativeEvent.isComposing) return;
        event.preventDefault();
        event.stopPropagation();
        requestClose();
      }}
      onPointerDown={event => { pressedBackdrop.current = event.target === ref.current; }}
      onClick={event => { if ((pressedBackdrop.current || event.detail === 0) && event.target === ref.current) requestClose(); }}
    >
      <header className="dialog-head">
        <h2>{title}</h2>
        <div className="dialog-head-actions">
          {actions}
          <Button variant="ghost" size="icon" className="quiet dialog-close" aria-label="关闭" onClick={requestClose}>
            <X size={16} />
          </Button>
        </div>
      </header>
      <div className="dialog-body">{children}</div>
      {discard && <Dialog title={pendingExit ? "关闭测试窗口？" : "放弃尚未保存的修改？"} presentation="sheet" onClose={() => setDiscard(null)}>
        <p>{pendingExit || "关闭后，本次填写的内容将丢失。"}</p>
        <div className="button-row dialog-footer">
          <Button variant="outline" type="button" onClick={() => setDiscard(null)}>{pendingExit ? "返回测试" : "继续编辑"}</Button>
          <Button variant={pendingExit ? "ghost" : "destructive"} type="button" className={pendingExit ? "quiet" : "danger"} onClick={() => { reset(); ref.current?.querySelectorAll("form").forEach(form => form.dispatchEvent(new CustomEvent("automedia:form-saved", { bubbles: true }))); ref.current?.close(); }}>{pendingExit ? "关闭窗口" : "放弃修改并关闭"}</Button>
        </div>
      </Dialog>}
    </NativeDialog>
  );
}

export type ConfirmRequest = {
  title: string;
  message: string;
  confirmLabel?: string;
  danger?: boolean;
  onConfirm: () => void;
};

export function useConfirm() {
  const [pending, setPending] = useState<ConfirmRequest | null>(null);
  const close = () => setPending(null);

  const element = pending && (
    <Dialog title={pending.title} presentation="sheet" onClose={close}>
      <p>{pending.message}</p>
      <div className="button-row">
        <Button variant="outline" onClick={close}>取消</Button>
        <Button variant={pending.danger === false ? "default" : "destructive"}
          className={pending.danger === false ? "primary" : "danger"}
          onClick={() => { close(); pending.onConfirm(); }}
        >
          {pending.confirmLabel || "确认"}
        </Button>
      </div>
    </Dialog>
  );

  return { ask: (request: ConfirmRequest) => setPending(request), element };
}

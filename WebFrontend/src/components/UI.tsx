import { ArrowLeft, MoreHorizontal, X } from "lucide-react";
import { type ChangeEvent, type InputHTMLAttributes, type ReactNode, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

/**
 * Keeps the locally composed value while an IME is active. URL-backed filters
 * otherwise update the route on every partial pinyin change and cancel the
 * composition in mobile browsers.
 */
export function ImeInput({
  value,
  onChange,
  ...props
}: Omit<InputHTMLAttributes<HTMLInputElement>, "value" | "onChange"> & {
  value: string;
  onChange: (event: ChangeEvent<HTMLInputElement>) => void;
}) {
  const composing = useRef(false);
  const [draft, setDraft] = useState(value);

  useEffect(() => {
    if (!composing.current) setDraft(value);
  }, [value]);

  return (
    <input
      {...props}
      value={draft}
      onCompositionStart={() => { composing.current = true; }}
      onCompositionEnd={(event) => {
        composing.current = false;
        setDraft(event.currentTarget.value);
        onChange(event as unknown as ChangeEvent<HTMLInputElement>);
      }}
      onChange={(event) => {
        setDraft(event.target.value);
        if (!composing.current) onChange(event);
      }}
    />
  );
}

export function PageHeader({
  title,
  actions,
}: {
  title: string;
  actions?: ReactNode;
}) {
  // The browser tab strip is the only place several open MediaAuto tabs can be
  // told apart, and every page routes its heading through here -- so this is
  // the one component that has to keep the document title honest.
  useEffect(() => {
    document.title = `${title} · MediaAuto`;
  }, [title]);

  return (
    <header className="page-header">
      <div>
        <h1>{title}</h1>
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </header>
  );
}

/**
 * A one-off decision that interrupts the page, driven by a native `<dialog>`:
 * the focus trap, Escape and the inert background come from the browser.
 * Closing always goes through `onClose`, whichever way it was triggered.
 */
export function Dialog({
  title,
  onClose,
  children,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement | null>(null);

  useEffect(() => {
    const node = ref.current;
    if (node && !node.open) node.showModal();
  }, []);

  return (
    <dialog
      className="dialog"
      ref={ref}
      aria-label={title}
      onClose={onClose}
      // A backdrop click lands on the dialog element itself; anything inside
      // reports one of the children as the target.
      onClick={(event) => { if (event.target === ref.current) ref.current?.close(); }}
    >
      <header className="dialog-head">
        <h2>{title}</h2>
        <button className="quiet" aria-label="关闭" onClick={() => ref.current?.close()}>
          <X size={16} />
        </button>
      </header>
      <div className="dialog-body">{children}</div>
    </dialog>
  );
}

/**
 * The in-page stand-in for `window.confirm`. The native one cannot be trusted
 * with an irreversible action: some browsers answer it `false` without ever
 * drawing a dialog, so the handler returns at its first line and the button
 * looks like it does nothing at all.
 *
 * `ask` records the pending decision, `element` is the dialog the page has to
 * render once. Nothing runs until the user picks the confirming button, and a
 * dismissal — button, Escape or backdrop — simply drops the request.
 */
export function useConfirm() {
  const [pending, setPending] = useState<ConfirmRequest | null>(null);
  const close = () => setPending(null);

  const element = pending && (
    <Dialog title={pending.title} onClose={close}>
      <p>{pending.message}</p>
      <div className="button-row">
        <button onClick={close}>取消</button>
        <button
          className={pending.danger === false ? "primary" : "danger"}
          onClick={() => { close(); pending.onConfirm(); }}
        >
          {pending.confirmLabel || "确认"}
        </button>
      </div>
    </Dialog>
  );

  return { ask: (request: ConfirmRequest) => setPending(request), element };
}

export type ConfirmRequest = {
  title: string;
  message: string;
  /** Defaults to 确认; name the actual outcome when it is destructive. */
  confirmLabel?: string;
  /** Destructive unless told otherwise — most decisions worth asking about are. */
  danger?: boolean;
  onConfirm: () => void;
};

/**
 * A filter whose options are few, short and fixed. Laid out like `.tabs`, but
 * it selects a value rather than a view, so every option stays visible and
 * choosing one costs a single click instead of opening a `<select>`.
 * Data-driven filters keep the `<select>`: their option list grows with the
 * user's data and would wrap the bar into several rows.
 */
export function SegmentedFilter({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: string;
  options: Array<[value: string, label: string]>;
  onChange: (value: string) => void;
}) {
  return (
    <div className="segmented" role="group" aria-label={label}>
      {options.map(([option, text]) => (
        <button
          key={option}
          type="button"
          aria-pressed={option === value}
          onClick={() => onChange(option)}
        >
          {text}
        </button>
      ))}
    </div>
  );
}

/**
 * Overflow menu for actions that should stay out of reach: page-level
 * destructive ones sit here instead of next to the buttons people use daily.
 */
export function MoreMenu({
  label = "更多",
  items,
}: {
  label?: string;
  items: Array<{ key: string; label: string; icon?: ReactNode; danger?: boolean; disabled?: boolean; onSelect: () => void }>;
}) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement | null>(null);
  const list = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    (list.current?.querySelector("button:not(:disabled)") as HTMLButtonElement | null)?.focus();
    const clicked = (event: MouseEvent) => {
      if (!box.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", clicked);
    return () => document.removeEventListener("mousedown", clicked);
  }, [open]);

  const move = (from: HTMLElement, step: number) => {
    const buttons = Array.from(list.current?.querySelectorAll<HTMLButtonElement>("button:not(:disabled)") || []);
    const next = buttons[(buttons.indexOf(from as HTMLButtonElement) + step + buttons.length) % buttons.length];
    next?.focus();
  };

  return (
    <div
      className="more-menu"
      ref={box}
      onKeyDown={(event) => {
        if (event.key === "Escape" && open) {
          setOpen(false);
          (box.current?.querySelector("button") as HTMLButtonElement | null)?.focus();
        }
        if (!open || !(event.target instanceof HTMLElement)) return;
        if (event.key === "ArrowDown") { event.preventDefault(); move(event.target, 1); }
        if (event.key === "ArrowUp") { event.preventDefault(); move(event.target, -1); }
      }}
    >
      <button aria-expanded={open} aria-haspopup="menu" aria-label={label} onClick={() => setOpen(!open)}>
        <MoreHorizontal size={16} />
      </button>
      {open && (
        <div className="more-menu-list" role="menu" ref={list}>
          {items.map((item) => (
            <button
              key={item.key}
              role="menuitem"
              className={item.danger ? "danger" : undefined}
              disabled={item.disabled}
              onClick={() => { setOpen(false); item.onSelect(); }}
            >
              {item.icon}{item.label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

export function DetailBackLink({ to, children }: { to: string; children: ReactNode }) {
  return (
    <Link className="detail-back" to={to}>
      <ArrowLeft size={15} />{children}
    </Link>
  );
}

// 表单里的开关自成一行：文案在左、开关在右，跟上面的输入框对齐成一列，
// 而不是一个孤零零浮在中间的方块。
export function SwitchField({
  label,
  checked,
  disabled,
  onChange,
}: {
  label: string;
  checked: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <label className="switch-field">
      <span>{label}</span>
      <input
        className="switch"
        type="checkbox"
        role="switch"
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
      />
    </label>
  );
}

/**
 * An empty list is the one screen a new user is guaranteed to read, so `hint`
 * carries the next step rather than another way of saying "nothing here".
 */
export function Empty({ children, hint }: { children: ReactNode; hint?: ReactNode }) {
  return (
    <div className="empty">
      <div>
        {children}
        {hint && <p className="empty-hint">{hint}</p>}
      </div>
    </div>
  );
}

export function Loading() {
  return <div className="empty">正在加载…</div>;
}

export function ErrorState({ error }: { error: unknown }) {
  return (
    <div className="empty error">
      {error instanceof Error ? error.message : "加载失败"}
    </div>
  );
}

export function ActionNotice({
  feedback,
}: {
  feedback?: { tone: "success" | "error"; message: string } | null;
}) {
  if (!feedback) return null;
  return (
    <p className={`action-notice ${feedback.tone}`} role="status" aria-live="polite">
      {feedback.message}
    </p>
  );
}

export function FormSection({
  title,
  hint,
  children,
}: {
  title: string;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <section className="form-section">
      <h3>{title}</h3>
      {hint && <p className="form-section-hint">{hint}</p>}
      <div className="form-grid">{children}</div>
    </section>
  );
}

export function Stat({
  label,
  value,
  tone,
  icon,
}: {
  label: string;
  value: ReactNode;
  tone?: "danger" | "warning" | "success";
  icon?: ReactNode;
}) {
  return (
    <article className={`stat ${tone || ""}`}>
      {/* A landmark for scanning a row of four, not information -- the label
          already says what the number is, so screen readers skip it. */}
      {icon && <span className="stat-icon" aria-hidden="true">{icon}</span>}
      <span className="stat-label">{label}</span>
      <strong>{value}</strong>
    </article>
  );
}

export function Status({ value, label }: { value: string; label?: string }) {
  return <span className={`status status-${value}`}>{label || value}</span>;
}

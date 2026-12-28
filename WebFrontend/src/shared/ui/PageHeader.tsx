import { Button } from "@/components/ui/button";
import { MoreHorizontal } from "lucide-react";
import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import { useCompactHeader } from "../../hooks";
import { Dialog } from "./Dialog";

export type HeaderAction = {
  key: string;
  label: string;
  icon?: ReactNode;
  disabled?: boolean;
  busy?: boolean;
  danger?: boolean;
  primary?: boolean;
  overflow?: boolean;
  hint?: string;
  onSelect: () => void;
};

export function PageHeader({
  title,
  actions = [],
  extra,
}: {
  title: string;
  actions?: HeaderAction[];
  extra?: ReactNode;
}) {
  useEffect(() => {
    document.title = `${title} · AutoMedia`;
  }, [title]);

  return (
    <header className={`page-header${title.length > 8 ? " page-header-long" : ""}`}>
      <div>
        <h1>{title}</h1>
      </div>
      <PageActions actions={actions} extra={extra} />
    </header>
  );
}

export function PageActions({ actions, extra }: { actions: HeaderAction[]; extra?: ReactNode }) {
  const compact = useCompactHeader();
  const open = actions.filter((action) => !action.overflow);
  const keep = open.find((action) => action.primary) || open[open.length - 1];
  const inline = compact ? open.filter((action) => action === keep) : open;
  const folded = actions.filter((action) => !inline.includes(action));

  if (!extra && !actions.length) return null;
  return (
    <div className="page-actions">
      {extra}
      {inline.map((action) => (
        <Button variant={action.danger ? "destructive" : action.primary ? "default" : "outline"}
          key={action.key}
          type="button"
          disabled={action.disabled}
          aria-busy={action.busy || undefined}
          onClick={action.onSelect}
        >
          {action.icon}{action.label}
        </Button>
      ))}
      {folded.length > 0 && <MoreMenu items={folded} />}
    </div>
  );
}

/** A single secondary command should never cost a trip through a menu.
 * Navigation stays an actual link; callers pass commands only. */
export function SecondaryActions({items}: {items: HeaderAction[]}) {
  if (!items.length) return null;
  const [only] = items;
  return items.length === 1
    ? <Button type="button" variant="outline" disabled={only.disabled}
        aria-busy={only.busy || undefined} onClick={only.onSelect}>{only.icon}{only.label}</Button>
    : <MoreMenu items={items}/>;
}

export function MoreMenu({
  label = "更多操作",
  items,
}: {
  label?: string;
  items: Array<{ key: string; label: string; icon?: ReactNode; hint?: string; danger?: boolean; disabled?: boolean; onSelect: () => void }>;
}) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement | null>(null);
  const list = useRef<HTMLDivElement | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const hintId = useId();
  const compact = useCompactHeader();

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
    if (!buttons.length) return;
    const index = buttons.indexOf(from as HTMLButtonElement);
    const next = index < 0 ? (step > 0 ? 0 : buttons.length - 1) : (index + step + buttons.length) % buttons.length;
    buttons[next]?.focus();
  };

  const select = (action: () => void) => {
    if (!compact) trigger.current?.focus({ preventScroll: true });
    else requestAnimationFrame(() => {
      if (document.activeElement === document.body) trigger.current?.focus({ preventScroll: true });
    });
    setOpen(false);
    action();
  };

  return (
    <div
      className="more-menu"
      ref={box}
      onKeyDown={(event) => {
        if (event.key === "Escape" && open && !compact) {
          setOpen(false);
          trigger.current?.focus({ preventScroll: true });
        }
        if (!open || !(event.target instanceof HTMLElement)) return;
        if (event.key === "ArrowDown") { event.preventDefault(); move(event.target, 1); }
        if (event.key === "ArrowUp") { event.preventDefault(); move(event.target, -1); }
      }}
    >
      <Button variant="outline" ref={trigger} aria-expanded={open} aria-haspopup="menu" aria-label={label} onClick={(event) => {
        if (compact) event.currentTarget.focus({ preventScroll: true });
        setOpen(!open);
      }}>
        <MoreHorizontal size={16} />
      </Button>
      {open && compact ? (
        <Dialog title={label} presentation="sheet" onClose={() => {
          setOpen(false);
          requestAnimationFrame(() => trigger.current?.focus({ preventScroll: true }));
        }}>
          <div ref={list} className="action-sheet" role="menu">{items.map(item => (
            <Button variant={item.danger ? "destructive" : "ghost"} key={item.key} type="button" role="menuitem" disabled={item.disabled} onClick={() => select(item.onSelect)}>
              {item.icon}<span>{item.label}{item.hint && <small>{item.hint}</small>}</span>
            </Button>
          ))}</div>
        </Dialog>
      ) : open && (
        <div
          className={`more-menu-list${items.some((item) => item.hint) ? " has-hints" : ""}`}
          role="menu"
          ref={list}
        >
          {items.map((item) => (
            <Button variant={item.danger ? "destructive" : "ghost"}
              key={item.key}
              role="menuitem"
              disabled={item.disabled}
              aria-describedby={item.hint ? `${hintId}-${item.key}` : undefined}
              onClick={() => select(item.onSelect)}
            >
              {item.icon}
              <span>
                {item.label}
                {item.hint && <small aria-hidden="true" id={`${hintId}-${item.key}`}>{item.hint}</small>}
              </span>
            </Button>
          ))}
        </div>
      )}
    </div>
  );
}

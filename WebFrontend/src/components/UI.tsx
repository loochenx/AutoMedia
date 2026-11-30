import { ArrowLeft, LoaderCircle, MoreHorizontal, Search, SlidersHorizontal, X } from "lucide-react";
import { type ChangeEvent, type InputHTMLAttributes, type ReactNode, useEffect, useId, useRef, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { useCompactHeader } from "../hooks";
import { posterReturnKey } from "./posterReturn";
import { useFormDrafts } from "./useFormDrafts";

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

export type HeaderAction = {
  key: string;
  label: string;
  icon?: ReactNode;
  disabled?: boolean;
  danger?: boolean;
  /** 页头上唯一保留下来的那个。不指定就取最后一个可见的。 */
  primary?: boolean;
  /** 任何宽度都收在「更多」里——归档、删除这类不该顺手点到的。 */
  overflow?: boolean;
  /** 一句人话，只在「更多」菜单里显示。页头上的按钮没地方放，也不需要。 */
  hint?: string;
  onSelect: () => void;
};

/**
 * 页头。标题之外只放操作，而「手机上留几个」这条规则写在这里，不写在各页里：
 * 订阅详情曾经一口气挂出五个按钮，390pt 上它们平分一行，每个都读不完自己的
 * 名字。现在窄屏一律「1 个主操作 + 更多」，宽屏按各页给的顺序摊开。
 */
export function PageHeader({
  title,
  actions = [],
  extra,
}: {
  title: string;
  actions?: HeaderAction[];
  /** 不是「操作」的页头控件，比如一个筛选开关；它不参与折叠。 */
  extra?: ReactNode;
}) {
  // The browser tab strip is the only place several open AutoMedia tabs can be
  // told apart, and every page routes its heading through here -- so this is
  // the one component that has to keep the document title honest.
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
  // 没有哪个自称主操作时，留下最后一个：页头的按钮本来就是从左到右由轻到重排的。
  const keep = open.find((action) => action.primary) || open[open.length - 1];
  // 折叠时保留原有的先后顺序，只是把留下的那个抽走——菜单里的次序和宽屏上一致，
  // 换个屏幕不该重新找一遍。
  const inline = compact ? open.filter((action) => action === keep) : open;
  const folded = actions.filter((action) => !inline.includes(action));

  if (!extra && !actions.length) return null;
  return (
    <div className="page-actions">
      {extra}
      {inline.map((action) => (
        <button
          key={action.key}
          type="button"
          className={action.danger ? "danger" : action.primary ? "primary" : undefined}
          disabled={action.disabled}
          onClick={action.onSelect}
        >
          {action.icon}{action.label}
        </button>
      ))}
      {folded.length > 0 && <MoreMenu items={folded} />}
    </div>
  );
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
  onClose,
  children,
}: {
  title: string;
  /** 作用于整个弹窗内容的操作，跟标题同排；逐条内容自己的操作不放这儿。 */
  actions?: ReactNode;
  /**
   * 打开后焦点落在哪儿，写成一个选择器；匹配不到就不管，交给浏览器。
   *
   * 不能用 React 的 autoFocus：它在挂载时就调 focus()，而那之后 showModal()
   * 会把焦点重新收走，落到头部那个关闭按钮上——打开一个「贴链接」的弹窗，
   * 焦点却在 ✕ 上。
   */
  initialFocus?: string;
  presentation?: "fullscreen" | "sheet";
  className?: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement | null>(null);
  const pressedBackdrop = useRef(false);
  const { dirty, reset } = useFormDrafts(ref, presentation === "fullscreen");
  const [discard, setDiscard] = useState(false);
  const requestClose = () => {
    if (dirty) setDiscard(true);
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
    <dialog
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
      // A backdrop click lands on the dialog element itself; anything inside
      // reports one of the children as the target.
      onPointerDown={event => { pressedBackdrop.current = event.target === ref.current; }}
      onClick={event => { if ((pressedBackdrop.current || event.detail === 0) && event.target === ref.current) requestClose(); }}
    >
      <header className="dialog-head">
        <h2>{title}</h2>
        <div className="dialog-head-actions">
          {actions}
          <button className="quiet dialog-close" aria-label="关闭" onClick={requestClose}>
            <X size={16} />
          </button>
        </div>
      </header>
      <div className="dialog-body">{children}</div>
      {discard && <Dialog title="放弃尚未保存的修改？" presentation="sheet" onClose={() => setDiscard(false)}>
        <p>关闭后，本次填写的内容将丢失。</p>
        <div className="button-row dialog-footer">
          <button type="button" onClick={() => setDiscard(false)}>继续编辑</button>
          <button type="button" className="danger" onClick={() => { reset(); ref.current?.querySelectorAll("form").forEach(form => form.dispatchEvent(new CustomEvent("automedia:form-saved", { bubbles: true }))); ref.current?.close(); }}>放弃修改并关闭</button>
        </div>
      </Dialog>}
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
    <Dialog title={pending.title} presentation="sheet" onClose={close}>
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
  showLabel = false,
  disabled = false,
}: {
  label: string;
  value: string;
  options: Array<[value: string, label: string]>;
  onChange: (value: string) => void;
  showLabel?: boolean;
  disabled?: boolean;
}) {
  const choices = (
    <div className="segmented" role="group" aria-label={label}>
      {options.map(([option, text]) => (
        <button
          key={option}
          type="button"
          disabled={disabled}
          aria-pressed={option === value}
          onClick={() => onChange(option)}
        >
          {text}
        </button>
      ))}
    </div>
  );
  return showLabel ? <div className="segmented-field"><span>{label}</span>{choices}</div> : choices;
}

type FilterSelect = {
  segmented?: boolean;
  key: string;
  label: string;
  value: string;
  /** 第一项是「不筛」那一档，清空与「有没有在生效」都以它为准。 */
  options: Array<[value: string, label: string]>;
  onChange: (value: string) => void;
};

const FOLD_AFTER = 3;

/**
 * 筛选条。以前每个页面自己拼一遍：同一个搜索框抄了三份，四条页面专属的
 * grid 规则各自在 1024 和 700 两个断点上再改一次，改一处就得比对另外四处。
 *
 * `search` 与 `children` 永远露在外面——一个页面总有一个「主要按什么筛」。
 * `filters` 是次级筛选，超过三个就折进「更多筛选」：资源库那五格一行在平板上
 * 本来就放不下，与其为它单开一条 grid 规则，不如让它收起来。
 */
export function FilterBar({
  search,
  filters = [],
  compactFilters = [],
  showApplied = false,
  onApplyFilters,
  children,
}: {
  search?: { value: string; placeholder: string; onChange: (value: string) => void };
  filters?: FilterSelect[];
  compactFilters?: FilterSelect[];
  showApplied?: boolean;
  onApplyFilters?: (values: Record<string, string>) => void;
  children?: ReactNode;
}) {
  const compact = useCompactHeader();
  const visible = compact ? [...filters, ...compactFilters] : filters;
  const applied = visible.flatMap(filter => {
    const option = filter.options.find(([value]) => value === filter.value);
    return option && option !== filter.options[0] ? [{ filter, label: option[1] }] : [];
  });
  return (
    <div className="filter-bar">
      {search && (
        <label className="filter-search">
          <Search size={16} />
          <ImeInput
            type="search"
            aria-label={search.placeholder}
            enterKeyHint="search"
            autoComplete="off"
            value={search.value}
            placeholder={search.placeholder}
            onChange={(event) => search.onChange(event.target.value)}
          />
        </label>
      )}
      {children}
      {visible.length > 0 && (compact || visible.length > FOLD_AFTER)
        ? <MoreFilters filters={visible} onApply={onApplyFilters} />
        : visible.map((filter) => <FilterField key={filter.key} filter={filter} />)}
      {showApplied && compact && applied.length > 0 && (
        <div className="applied-filters" role="group" aria-label="已生效的筛选">
          {applied.map(({ filter, label }) => (
            <button type="button" key={filter.key} aria-label={`移除筛选：${label}`} onClick={() => filter.onChange(filter.options[0]?.[0] ?? "")}>
              {label}<X size={14} aria-hidden="true" />
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function FilterField({ filter, showLabel = false }: { filter: FilterSelect; showLabel?: boolean }) {
  if (filter.segmented) {
    return <SegmentedFilter label={filter.label} value={filter.value} options={filter.options}
      onChange={filter.onChange} showLabel={showLabel} />;
  }
  const select = (
    <select
      aria-label={filter.label}
      value={filter.value}
      onChange={(event) => filter.onChange(event.target.value)}
    >
      {filter.options.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
    </select>
  );
  return showLabel ? <label><span>{filter.label}</span>{select}</label> : select;
}

/**
 * 折起来的次级筛选。按钮上带一个「几条在生效」的计数：收起来的条件要是看不出
 * 它在起作用，下一次搜不到东西时没人想得起这里还压着四个筛选。
 */
function MoreFilters({ filters, onApply }: { filters: FilterSelect[]; onApply?: (values: Record<string, string>) => void }) {
  const [open, setOpen] = useState(false);
  const compact = useCompactHeader();
  const trigger = useRef<HTMLButtonElement>(null);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const box = useRef<HTMLDivElement | null>(null);
  const active = filters.filter(filter => filter.options.slice(1).some(([value]) => value === filter.value));
  const closeSheet = () => {
    setOpen(false);
    requestAnimationFrame(() => trigger.current?.focus({ preventScroll: true }));
  };

  useEffect(() => {
    if (!open) return;
    const clicked = (event: MouseEvent) => {
      if (!box.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", clicked);
    return () => document.removeEventListener("mousedown", clicked);
  }, [open]);

  return (
    <div
      className="more-filters"
      ref={box}
      onKeyDown={(event) => {
        if (event.key !== "Escape" || !open || compact) return;
        setOpen(false);
        (box.current?.querySelector("button") as HTMLButtonElement | null)?.focus();
      }}
    >
      <button
        type="button"
        className={active.length ? "subtle" : undefined}
        aria-expanded={open}
        aria-haspopup="dialog"
        ref={trigger}
        onClick={(event) => {
          if (compact) event.currentTarget.focus({ preventScroll: true });
          setDraft(Object.fromEntries(filters.map(filter => [filter.key, filter.value])));
          setOpen(!open);
        }}
      >
        <SlidersHorizontal size={16} />
        更多筛选{active.length ? `（${active.length}）` : ""}
      </button>
      {open && compact ? <Dialog title="筛选" presentation="sheet" onClose={closeSheet}>
        <div className="filter-sheet-fields">{filters.map(filter => <FilterField key={filter.key} showLabel filter={{ ...filter, value: draft[filter.key] ?? filter.value, onChange: value => setDraft(current => ({ ...current, [filter.key]: value })) }} />)}</div>
        <div className="button-row dialog-footer">
          <button type="button" onClick={() => setDraft(Object.fromEntries(filters.map(filter => [filter.key, filter.options[0]?.[0] ?? ""])))}>重置</button>
          <button type="button" className="primary" onClick={() => {
            const changed = filters.filter(filter => draft[filter.key] !== undefined && draft[filter.key] !== filter.value);
            if (changed.length && onApply) onApply(Object.fromEntries(changed.map(filter => [filter.key, draft[filter.key]])));
            else changed.forEach(filter => filter.onChange(draft[filter.key]));
            closeSheet();
          }}>查看结果</button>
        </div>
      </Dialog> : open && (
        <div className="more-filters-panel" role="group" aria-label="更多筛选">
          {filters.map((filter) => (
            <FilterField key={filter.key} filter={filter} showLabel />
          ))}
          <button
            type="button"
            disabled={!active.length}
            onClick={() => active.forEach((filter) => filter.onChange(filter.options[0]?.[0] ?? ""))}
          >
            清空筛选
          </button>
        </div>
      )}
    </div>
  );
}

/**
 * Overflow menu for actions that should stay out of reach: page-level
 * destructive ones sit here instead of next to the buttons people use daily.
 */
export function MoreMenu({
  label = "更多操作",
  items,
}: {
  /**
   * 这个按钮只有图标，`label` 就是它的全名——手机上底栏还有一个写着「更多」的
   * 导航按钮，同屏两个「更多」读屏分不出谁是谁。列表里一行一个的溢出菜单还要
   * 再带上是哪一行（「更多操作：将夜」），否则一页能听见五遍同一个名字。
   */
  label?: string;
  items: Array<{ key: string; label: string; icon?: ReactNode; hint?: string; danger?: boolean; disabled?: boolean; onSelect: () => void }>;
}) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement | null>(null);
  const list = useRef<HTMLDivElement | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  // 副标题挂成 description 而不是名字的一部分：aria-hidden 把它从「这一项叫什么」
  // 里摘出去（否则名字会变成「归档 停止派新任务，……」），aria-describedby 再把
  // 同一段文字作为说明交回给读屏。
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
      <button ref={trigger} aria-expanded={open} aria-haspopup="menu" aria-label={label} onClick={(event) => {
        if (compact) event.currentTarget.focus({ preventScroll: true });
        setOpen(!open);
      }}>
        <MoreHorizontal size={16} />
      </button>
      {open && compact ? (
        <Dialog title={label} presentation="sheet" onClose={() => {
          setOpen(false);
          requestAnimationFrame(() => trigger.current?.focus({ preventScroll: true }));
        }}>
          <div ref={list} className="action-sheet" role="menu">{items.map(item => (
            <button key={item.key} type="button" role="menuitem" className={item.danger ? "danger" : undefined} disabled={item.disabled} onClick={() => select(item.onSelect)}>
              {item.icon}<span>{item.label}{item.hint && <small>{item.hint}</small>}</span>
            </button>
          ))}</div>
        </Dialog>
      ) : open && (
        <div
          className={`more-menu-list${items.some((item) => item.hint) ? " has-hints" : ""}`}
          role="menu"
          ref={list}
        >
          {items.map((item) => (
            <button
              key={item.key}
              role="menuitem"
              className={item.danger ? "danger" : undefined}
              disabled={item.disabled}
              aria-describedby={item.hint ? `${hintId}-${item.key}` : undefined}
              onClick={() => select(item.onSelect)}
            >
              {item.icon}
              <span>
                {item.label}
                {item.hint && <small aria-hidden="true" id={`${hintId}-${item.key}`}>{item.hint}</small>}
              </span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

/**
 * 列表的底边。以前是一个「下一页」，点了就把当前这 50 条换掉——想回上一页只能
 * 按浏览器后退，而且屏幕上从来没有一个数字告诉你这一共有多少条。
 *
 * 现在是累加的：点一次多一页，行数与总数一直摆在旁边。全部加载完就只剩那行
 * 数字——筛完之后「共 37 条」是这一页别处答不上来的问题，而「已全部加载」不是。
 */
export function LoadMore({
  loaded,
  total,
  loading,
  failed,
  onMore,
}: {
  loaded: number;
  total?: number;
  loading?: boolean;
  failed?: boolean;
  /** 没有下一页时不传，底边只剩计数。 */
  onMore?: () => void;
}) {
  if (!loaded) return null;
  return (
    <div className="load-more">
      {failed && <span role="alert">下一页加载失败，已加载的内容仍可查看。</span>}
      {onMore && (
        <button type="button" disabled={loading} onClick={onMore}>
          {loading ? "加载中…" : failed ? "重试加载" : "加载更多"}
        </button>
      )}
      <span>
        {onMore && total !== undefined ? `已加载 ${loaded} / 共 ${total} 条`
          : onMore ? `已加载 ${loaded} 条`
            : `共 ${total ?? loaded} 条`}
      </span>
    </div>
  );
}

export function DetailBackLink({ to, children }: { to: string; children: ReactNode }) {
  const { state } = useLocation();
  const key = posterReturnKey(state, to);
  return (
    <Link className="detail-back" to={to} state={key ? { posterReturnKey: key } : undefined}>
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

/**
 * `children` 是这次到底在等什么。有具体进度可说的地方（比如扫描一个分享目录，
 * 一秒读一个目录、要读几十个）就把那句话传进来——通用的「正在加载…」占着
 * 视觉中心、真正在动的那行字挤在框外面，是把层级说反了。
 */
export function Loading({ children }: { children?: ReactNode }) {
  return <div className="empty loading-state" aria-live="polite">
    <div><LoaderCircle size={18} aria-hidden="true" /><span>{children || "正在加载…"}</span></div>
  </div>;
}

export function ErrorState({ error }: { error: unknown }) {
  return (
    <div className="empty error" role="alert">
      {error instanceof Error ? error.message : "加载失败"}
    </div>
  );
}

export function ActionNotice({
  feedback,
}: {
  feedback?: { tone: "success" | "error" | "warning"; message: string } | null;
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
  hint,
  tone,
  icon,
}: {
  label: string;
  value: ReactNode;
  /** 一句参照系：光看「14」读不出是多是少，得有个上一周或者总数摆着。 */
  hint?: ReactNode;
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
      {hint && <small>{hint}</small>}
    </article>
  );
}

export function Status({ value, label }: { value: string; label?: string }) {
  return <span className={`status status-${value}`}>{label || value}</span>;
}

export function Tabs<T extends string>({
  label,
  value,
  items,
  onChange,
  className = "tabs",
  children,
}: {
  label: string;
  value: T;
  items: Array<{ key: T; label: ReactNode; disabled?: boolean }>;
  onChange: (key: T) => void;
  className?: string;
  children: ReactNode;
}) {
  const id = useId();
  const list = useRef<HTMLDivElement>(null);
  return <>
    <div ref={list} className={className} role="tablist" aria-label={label}>
      {items.map((item) => (
        <button
          key={item.key}
          type="button"
          role="tab"
          id={`${id}-tab-${item.key}`}
          aria-controls={`${id}-panel-${item.key}`}
          tabIndex={item.key === value ? 0 : -1}
          onKeyDown={(event) => {
            const buttons = Array.from(list.current!.querySelectorAll<HTMLButtonElement>("button:enabled"));
            const index = buttons.indexOf(event.currentTarget);
            let next: number;
            switch (event.key) {
              case "ArrowRight": next = (index + 1) % buttons.length; break;
              case "ArrowLeft": next = (index + buttons.length - 1) % buttons.length; break;
              case "Home": next = 0; break;
              case "End": next = buttons.length - 1; break;
              default: return;
            }
            event.preventDefault();
            buttons[next].focus();
            buttons[next].click();
          }}
          aria-selected={item.key === value}
          className={item.key === value ? "active" : undefined}
          disabled={item.disabled}
          onClick={() => onChange(item.key)}
        >
          {item.label}
        </button>
      ))}
    </div>
    {items.map(item => (
      <div key={item.key} role="tabpanel" id={`${id}-panel-${item.key}`}
        aria-labelledby={`${id}-tab-${item.key}`} hidden={item.key !== value} tabIndex={0}>
        {item.key === value && children}
      </div>
    ))}
  </>;
}

export function OffsetPager({
  offset,
  limit,
  total,
  hasNext,
  disabled = false,
  label = "分页",
  onChange,
}: {
  offset: number;
  limit: number;
  total?: number;
  hasNext?: boolean;
  disabled?: boolean;
  label?: string;
  onChange: (nextOffset: number) => void;
}) {
  const safeLimit = Math.max(1, limit);
  const page = Math.floor(Math.max(0, offset) / safeLimit) + 1;
  const totalPages = total !== undefined ? Math.max(1, Math.ceil(total / safeLimit)) : undefined;
  const canPrev = offset > 0;
  const canNext = hasNext !== undefined
    ? hasNext
    : total !== undefined
      ? offset + safeLimit < total
      : false;
  if (!canPrev && !canNext) return null;

  return (
    <nav className="offset-pager" aria-label={label}>
      <span>
        {totalPages !== undefined ? `第 ${page} / ${totalPages} 页 · 共 ${total} 条` : `第 ${page} 页`}
      </span>
      <div className="button-row">
        <button
          type="button"
          disabled={disabled || !canPrev}
          onClick={() => onChange(Math.max(0, offset - safeLimit))}
        >
          上一页
        </button>
        <button
          type="button"
          disabled={disabled || !canNext}
          onClick={() => onChange(offset + safeLimit)}
        >
          下一页
        </button>
      </div>
    </nav>
  );
}

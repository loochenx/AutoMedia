import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { Search, SlidersHorizontal, X } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useCompactHeader } from "../../hooks";
import { ImeInput } from "./Controls";
import { Dialog } from "./Dialog";

export function SegmentedFilter({
  label,
  value,
  options,
  onChange,
  showLabel = false,
  disabled = false,
  presentation = "auto",
}: {
  label: string;
  value: string;
  options: Array<[value: string, label: string, count?: number | string]>;
  onChange: (value: string) => void;
  showLabel?: boolean;
  disabled?: boolean;
  presentation?: "auto" | "chips";
}) {
  // Filters, not tabpanels: retain native button keyboard and pressed semantics.
  const chips = presentation === "chips" || options.length >= 5;
  const choices = (
    <div className={chips ? "segmented segmented-chips" : "segmented"} role="group" aria-label={label}>
      {options.map(([option, text, count]) => (
        <Button variant="outline"
          key={option}
          type="button"
          disabled={disabled}
          aria-pressed={option === value}
          onClick={() => onChange(option)}
        >
          {text}{count != null && <> <b>{count}</b></>}
        </Button>
      ))}
    </div>
  );
  return showLabel ? <div className="segmented-field"><span>{label}</span>{choices}</div> : choices;
}

export type FilterSelect = {
  segmented?: boolean;
  key: string;
  label: string;
  value: string;
  options: Array<[value: string, label: string]>;
  onChange: (value: string) => void;
};

const FOLD_AFTER = 3;

export function FilterBar({
  search,
  filters = [],
  compactFilters = [],
  showApplied = false,
  onApplyFilters,
  children,
}: {
  search?: { value: string; placeholder: string; onChange: (value: string, session?: symbol) => void; trackHistory?: boolean };
  filters?: FilterSelect[];
  compactFilters?: FilterSelect[];
  showApplied?: boolean;
  onApplyFilters?: (values: Record<string, string>) => void;
  children?: ReactNode;
}) {
  const compact = useCompactHeader();
  const visible = compact ? [...filters, ...compactFilters] : filters;
  const edit = useRef<symbol | undefined>(undefined);
  const endEdit = () => { edit.current = undefined; };
  const searchInput = useRef<HTMLInputElement>(null);
  const folded = compact ? visible.length > 1 : visible.length > FOLD_AFTER;
  const applied = visible.flatMap(filter => {
    const option = filter.options.find(([value]) => value === filter.value);
    return option && option !== filter.options[0] ? [{ filter, label: option[1] }] : [];
  });
  return (
    <div className="filter-bar">
      {search && (
        <div className="filter-search">
          <Search size={16} />
          <ImeInput
            ref={searchInput}
            type="search"
            aria-label={search.placeholder}
            enterKeyHint="search"
            autoComplete="off"
            value={search.value}
            placeholder={search.placeholder}
            onBlur={endEdit}
            onKeyDown={event => {
              if (event.key === "Enter" && !event.nativeEvent.isComposing && event.keyCode !== 229) endEdit();
            }}
            onChange={event => {
              if (search.trackHistory) search.onChange(event.target.value, edit.current ??= Symbol());
              else search.onChange(event.target.value);
            }}
          />
          {search.value && (
            <Button variant="ghost" size="icon" type="button" aria-label="清空搜索"
              onClick={() => {
                searchInput.current?.focus({ preventScroll: true });
                endEdit();
                search.onChange("");
              }}>
              <X size={16} aria-hidden="true" />
            </Button>
          )}
        </div>
      )}
      {children}
      {folded
        ? <MoreFilters filters={visible} onApply={onApplyFilters} />
        : visible.map((filter) => <FilterField key={filter.key} filter={filter} native={compact} />)}
      {showApplied && folded && applied.length > 0 && (
        <div className="applied-filters" role="group" aria-label="已生效的筛选">
          {applied.map(({ filter, label }) => (
            <Button variant="outline" type="button" key={filter.key} aria-label={`移除筛选：${label}`} onClick={() => filter.onChange(filter.options[0]?.[0] ?? "")}>
              {label}<X size={14} aria-hidden="true" />
            </Button>
          ))}
        </div>
      )}
    </div>
  );
}

function FilterField({ filter, showLabel = false, native = false }: { filter: FilterSelect; showLabel?: boolean; native?: boolean }) {
  if (filter.segmented && !native) {
    return <SegmentedFilter label={filter.label} value={filter.value} options={filter.options}
      onChange={filter.onChange} showLabel={showLabel} />;
  }
  const select = (
    <NativeSelect
      aria-label={filter.label}
      value={filter.value}
      onChange={(event) => filter.onChange(event.target.value)}
    >
      {filter.options.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
    </NativeSelect>
  );
  return showLabel ? <Label><span>{filter.label}</span>{select}</Label> : select;
}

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
      <Button variant={active.length ? "accent" : "outline"}
        type="button"
        aria-expanded={open}
        aria-haspopup={compact ? "dialog" : undefined}
        ref={trigger}
        onClick={(event) => {
          if (compact) event.currentTarget.focus({ preventScroll: true });
          setDraft(Object.fromEntries(filters.map(filter => [filter.key, filter.value])));
          setOpen(!open);
        }}
      >
        <SlidersHorizontal size={16} />
        更多筛选{active.length ? `（${active.length}）` : ""}
      </Button>
      {open && compact ? <Dialog title="筛选" presentation="sheet" onClose={closeSheet}>
        <div className="filter-sheet-fields">{filters.map(filter => <FilterField key={filter.key} showLabel filter={{ ...filter, value: draft[filter.key] ?? filter.value, onChange: value => setDraft(current => ({ ...current, [filter.key]: value })) }} />)}</div>
        <div className="button-row dialog-footer">
          <Button variant="outline" type="button" onClick={() => setDraft(Object.fromEntries(filters.map(filter => [filter.key, filter.options[0]?.[0] ?? ""])))}>重置</Button>
          <Button variant="default" type="button" onClick={() => {
            const changed = filters.filter(filter => draft[filter.key] !== undefined && draft[filter.key] !== filter.value);
            if (changed.length && onApply) onApply(Object.fromEntries(changed.map(filter => [filter.key, draft[filter.key]])));
            else changed.forEach(filter => filter.onChange(draft[filter.key]));
            closeSheet();
          }}>查看结果</Button>
        </div>
      </Dialog> : open && (
        <div className="more-filters-panel" role="group" aria-label="更多筛选">
          {filters.map((filter) => (
            <FilterField key={filter.key} filter={filter} showLabel />
          ))}
          <Button variant="outline"
            type="button"
            disabled={!active.length}
            onClick={() => {
              if (onApply) onApply(Object.fromEntries(active.map(filter => [filter.key, filter.options[0]?.[0] ?? ""])));
              else active.forEach(filter => filter.onChange(filter.options[0]?.[0] ?? ""));
            }}
          >
            清空筛选
          </Button>
        </div>
      )}
    </div>
  );
}

import { Label } from "@/components/ui/label";
import { Input } from "@/components/ui/input";
import { NativeCheckbox } from "@/components/ui/checkbox";
import { Button } from "@/components/ui/button";
import { type Ref, type ChangeEvent, type InputHTMLAttributes, type ReactNode, useEffect, useId, useRef, useState } from "react";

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
  ref?: Ref<HTMLInputElement>;
  value: string;
  onChange: (event: ChangeEvent<HTMLInputElement>) => void;
}) {
  const composing = useRef(false);
  const [draft, setDraft] = useState(value);

  useEffect(() => {
    if (!composing.current) setDraft(value);
  }, [value]);

  return (
    <Input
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
    <Label className="switch-field">
      <span>{label}</span>
      <NativeCheckbox
        className="switch"
        type="checkbox"
        role="switch"
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
      />
    </Label>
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
        <Button variant="outline"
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
        </Button>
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

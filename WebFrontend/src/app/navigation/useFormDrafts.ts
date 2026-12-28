import { type RefObject, useCallback, useEffect, useRef, useState } from "react";
import { useUnsavedChanges } from "./DraftContext";

type Control = HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement;
const fields = 'input:not([type="search"]):not([type="hidden"]):not([readonly]), textarea:not([readonly]), select:not([disabled])';
function value(field: Control) {
  return field instanceof HTMLInputElement && ["checkbox", "radio"].includes(field.type)
    ? String(field.checked) : field.value;
}
function snapshot(scope: Element, loose: boolean) {
  // A form owns its fields. Do not also put them in the dialog-wide
  // baseline when showModal focuses a header action first.
  const controls = Array.from(scope.querySelectorAll<Control>(fields)).filter(field =>
    !loose || (!field.closest("form") && field.closest("dialog") === scope));
  return new Map(controls.map(field => [field, value(field)]));
}

export function useFormDrafts(root: RefObject<HTMLElement | null>, loose = false) {
  const drafts = useRef(new Map<Element, Map<Control, string>>());
  const [dirty, setDirty] = useState(false);
  const { markSaved } = useUnsavedChanges(dirty);
  const reset = useCallback(() => {
    drafts.current.clear(); setDirty(false); markSaved();
  }, [markSaved]);
  useEffect(() => {
    if (!dirty) return;
    const node = root.current;
    if (!node) return;
    const observer = new MutationObserver(records => {
      const removedFields = records.some(record => Array.from(record.removedNodes).some(removed =>
        removed instanceof Element && (removed.matches(fields) || removed.querySelector(fields))));
      if (!removedFields) return;
      for (const [scope, original] of drafts.current) {
        if (!node.contains(scope) || [...original.keys()].every(field => !node.contains(field))) drafts.current.delete(scope);
      }
      const remaining = [...drafts.current.values()].some(original => [...original].some(([field, before]) => node.contains(field) && value(field) !== before));
      setDirty(remaining);
      if (!remaining) markSaved();
    });
    observer.observe(node, { subtree: true, childList: true });
    return () => observer.disconnect();
  }, [dirty, root, markSaved]);
  useEffect(() => {
    const node = root.current;
    if (!node) return;
    const scopeOf = (target: EventTarget | null) => {
      if (!(target instanceof Element) || !node.contains(target)) return null;
      if (node.matches("dialog") && target.closest("dialog") !== node) return null;
      const form = target.closest("form");
      if (form && node.contains(form)) return form;
      return loose && !form ? node : null;
    };
    const prepare = (event: Event) => {
      const scope = scopeOf(event.target);
      if (!scope) return;
      const original = drafts.current.get(scope);
      if (original) {
        const target = event.target;
        if (target instanceof Element && target.matches(fields) && !original.has(target as Control)) {
          original.set(target as Control, value(target as Control));
        }
        return;
      }
      for (const previous of drafts.current.keys()) {
        if (!node.contains(previous)) drafts.current.delete(previous);
      }
      drafts.current.set(scope, snapshot(scope, loose && scope === node));
    };
    const changed = (event: Event) => {
      const scope = scopeOf(event.target);
      if (!scope) return;
      if (!drafts.current.has(scope)) {
        const initial = snapshot(scope, loose && scope === node);
        const target = event.target;
        if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) {
          initial.set(target, target instanceof HTMLInputElement && ["checkbox", "radio"].includes(target.type)
            ? String(target.defaultChecked) : target.defaultValue);
        }
        // Selects may be changed by assistive input without a prior focus/pointer
        // event. The DOM already contains the NEW value; use the saved default.
        if (target instanceof HTMLSelectElement && !target.multiple) {
          const options = Array.from(target.options);
          const selected = options.find(option => option.defaultSelected) ?? options.find(option => !option.disabled);
          initial.set(target, selected?.value ?? "");
        }
        drafts.current.set(scope, initial);
      }
      setDirty([...drafts.current].some(([element, original]) => element.isConnected
        && [...original].some(([field, before]) => field.isConnected && value(field) !== before)));
    };
    const saved = (event: Event) => {
      const scope = scopeOf(event.target);
      if (scope) drafts.current.delete(scope);
      const remaining = [...drafts.current].some(([element, original]) => element.isConnected
        && [...original].some(([field, before]) => field.isConnected && value(field) !== before));
      setDirty(remaining);
      if (!remaining) markSaved();
    };
    for (const name of ["focusin", "pointerdown", "beforeinput"]) node.addEventListener(name, prepare, true);
    for (const name of ["input", "change"]) node.addEventListener(name, changed, true);
    node.addEventListener("automedia:form-saved", saved);
    return () => {
      for (const name of ["focusin", "pointerdown", "beforeinput"]) node.removeEventListener(name, prepare, true);
      for (const name of ["input", "change"]) node.removeEventListener(name, changed, true);
      node.removeEventListener("automedia:form-saved", saved);
    };
  }, [root, loose, markSaved]);
  return { dirty, reset };
}

import { type RefObject, useCallback, useEffect, useRef, useState } from "react";
import { useUnsavedChanges } from "../contexts/DraftContext";

type Control = HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement;
const fields = 'input:not([type="search"]):not([type="hidden"]):not([readonly]), textarea:not([readonly]), select:not([disabled])';
function value(field: Control) {
  return field instanceof HTMLInputElement && ["checkbox", "radio"].includes(field.type)
    ? String(field.checked) : field.value;
}
function snapshot(scope: Element) {
  return new Map(Array.from(scope.querySelectorAll<Control>(fields), field => [field, value(field)]));
}

export function useFormDrafts(root: RefObject<HTMLElement | null>, loose = false) {
  const drafts = useRef(new Map<Element, Map<Control, string>>());
  const [dirty, setDirty] = useState(false);
  const { markSaved } = useUnsavedChanges(dirty);
  const reset = useCallback(() => {
    drafts.current.clear(); setDirty(false); markSaved();
  }, [markSaved]);
  useEffect(() => {
    const node = root.current;
    if (!node) return;
    const scopeOf = (target: EventTarget | null) => {
      if (!(target instanceof Element) || !node.contains(target)) return null;
      return target.closest("form") || (loose ? node : null);
    };
    const prepare = (event: Event) => {
      const scope = scopeOf(event.target);
      if (scope && !drafts.current.has(scope)) drafts.current.set(scope, snapshot(scope));
    };
    const changed = (event: Event) => {
      const scope = scopeOf(event.target);
      if (!scope) return;
      if (!drafts.current.has(scope)) {
        const initial = snapshot(scope);
        const target = event.target;
        if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) {
          initial.set(target, target instanceof HTMLInputElement && ["checkbox", "radio"].includes(target.type)
            ? String(target.defaultChecked) : target.defaultValue);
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
    node.addEventListener("mediaauto:form-saved", saved);
    const observer = new MutationObserver(() => {
      for (const [scope, original] of drafts.current) {
        if (!scope.isConnected || [...original.keys()].every(field => !field.isConnected)) drafts.current.delete(scope);
      }
      const remaining = [...drafts.current].some(([, original]) => [...original].some(([field, before]) => field.isConnected && value(field) !== before));
      setDirty(remaining);
      if (!remaining) markSaved();
    });
    observer.observe(node, { subtree: true, childList: true });
    return () => {
      observer.disconnect();
      for (const name of ["focusin", "pointerdown", "beforeinput"]) node.removeEventListener(name, prepare, true);
      for (const name of ["input", "change"]) node.removeEventListener(name, changed, true);
      node.removeEventListener("mediaauto:form-saved", saved);
    };
  }, [root, loose, markSaved]);
  return { dirty, reset };
}

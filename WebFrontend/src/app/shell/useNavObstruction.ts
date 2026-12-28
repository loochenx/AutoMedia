import { useEffect, useRef } from "react";

/** A deployment can inject its own corner control outside the app. Do not
 * reserve space for it on ordinary visits, or observe changes in our lists. */
export function useNavObstruction() {
  const ref = useRef<HTMLElement>(null);
  useEffect(() => {
    const nav = ref.current;
    const root = nav?.closest("#root");
    if (!nav || !root || !document.elementFromPoint) return;
    const mobile = window.matchMedia("(max-width: 767px)");
    let frame = 0;
    const measure = () => {
      let inset = 0;
      if (mobile.matches) {
        const rect = nav.getBoundingClientRect();
        const tab = nav.lastElementChild?.getBoundingClientRect();
        // Probe the *unobstructed* fifth tab, independent of any current inset.
        const hit = tab && document.elementFromPoint(rect.right - rect.width / 10, tab.top + tab.height / 2);
        if (hit && !root.contains(hit)) {
          for (let node: Element | null = hit; node && node !== document.body; node = node.parentElement) {
            if (getComputedStyle(node).position !== "fixed") continue;
            const edge = rect.right - node.getBoundingClientRect().left;
            if (edge > 0 && edge <= rect.width / 3) inset = Math.ceil(edge + 8);
            break;
          }
        }
      }
      if (inset) nav.style.setProperty("--nav-obstruction-right", inset + "px");
      else nav.style.removeProperty("--nav-obstruction-right");
    };
    const schedule = () => { cancelAnimationFrame(frame); frame = requestAnimationFrame(measure); };
    const widgets = new MutationObserver(schedule);
    const observeWidgets = () => {
      widgets.disconnect();
      if (mobile.matches) for (const sibling of document.body.children) {
        if (sibling === root || sibling.matches("script, style, link")) continue;
        widgets.observe(sibling, { childList: true, subtree: true, attributes: true, attributeFilter: ["style", "class", "hidden", "open"] });
      }
      schedule();
    };
    const siblings = new MutationObserver(observeWidgets);
    siblings.observe(document.body, { childList: true });
    mobile.addEventListener("change", observeWidgets);
    window.addEventListener("resize", schedule);
    observeWidgets();
    return () => {
      siblings.disconnect();
      widgets.disconnect();
      window.removeEventListener("resize", schedule);
      mobile.removeEventListener("change", observeWidgets);
      cancelAnimationFrame(frame);
    };
  }, []);
  return ref;
}

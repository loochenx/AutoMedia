import { expect, type CDPSession } from "@playwright/test";
import { nativeTabTitle } from "./nativeTabFixture";

type ReadReply = {
  id?: number;
  result?: { result?: { value?: unknown }; exceptionDetails?: unknown };
  error?: { message?: string };
};

// Read the existing Chromium native target itself. The test's real click has
// already opened this target; there is deliberately no createTarget, navigation,
// JavaScript click, synthetic Page, or app state mutation here. Chromium may
// omit/delay Playwright's page event even after its native tab has loaded.
export async function expectLoadedNativeTarget(cdp: CDPSession, targetId: string, expected: string) {
  const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: false });
  let sequence = 0;
  let pending: { id: number; resolve: (r?: ReadReply) => void } | undefined;
  const receive = (event: { sessionId: string; message: string }) => {
    if (event.sessionId !== sessionId || !pending) return;
    const response: ReadReply = JSON.parse(event.message);
    if (response.id === pending.id) pending.resolve(response);
  };
  cdp.on("Target.receivedMessageFromTarget", receive);

  const expression = `(() => {
    const visible = element => {
      if (!element) return false;
      const rect = element.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return false;
      for (let ancestor=element; ancestor; ancestor=ancestor.parentElement) {
        const css=getComputedStyle(ancestor);
        if (ancestor.hidden || css.display==="none" || css.visibility==="hidden" ||
            css.visibility==="collapse" || Number(css.opacity)===0) return false;
      }
      return true;
    };
    const exact = (selector,text) => Array.from(document.querySelectorAll(selector))
      .find(e => e.textContent?.trim()===text);
    return {
      url: location.href,
      documentReady: document.readyState==="complete",
      visibleDocument: document.visibilityState==="visible",
      title: visible(exact("h1", ${JSON.stringify(nativeTabTitle)})),
      episodeHeading: visible(exact("h2", "每集状态")),
      episodeContent: visible(exact(".episode span", "样本第一集")),
      backLink: visible(exact("a", "返回媒体库"))
    };
  })()`;

  async function read() {
    const id = ++sequence;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const reply = new Promise<ReadReply | undefined>(resolve => {
      pending = { id, resolve };
      timer = setTimeout(() => resolve(undefined), 750);
    });
    try {
      await cdp.send("Target.sendMessageToTarget", {
        sessionId,
        message: JSON.stringify({ id, method: "Runtime.evaluate", params: { expression, returnByValue: true } }),
      });
      const response = await reply;
      if (response?.error && !/context.*(destroyed|find)|Cannot find context/i.test(response.error.message ?? "")) {
        throw Error("Native target read failed: " + (response.error.message ?? "CDP error"));
      }
      return response?.result?.exceptionDetails ? undefined : response?.result?.result?.value;
    } finally {
      if (timer !== undefined) clearTimeout(timer);
      pending = undefined;
    }
  }

  try {
    // Poll only a read of the exact target, never repeat the opening gesture.
    await expect.poll(read, { message: "Native child rendered the built detail page visibly" }).toEqual({
      url: expected, documentReady: true, visibleDocument: true, title: true,
      episodeHeading: true, episodeContent: true, backLink: true,
    });
  } finally {
    cdp.off("Target.receivedMessageFromTarget", receive);
    await cdp.send("Target.detachFromTarget", { sessionId }).catch(() => {});
  }
}

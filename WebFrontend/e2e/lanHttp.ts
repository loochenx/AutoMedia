import { expect, type Page } from "@playwright/test";

const origin = "http://automedia.test";
export const requestIdV4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

export async function serveLanHttp(page: Page, baseURL?: string) {
  if (!baseURL) throw new Error("Playwright baseURL is required");
  // Keep the browser origin genuinely insecure while serving the built app locally.
  await page.route(`${origin}/**`, async route => {
    const url = new URL(route.request().url());
    // Retry ECONNRESET only for the local test site's read-only navigation.
    const navigation = route.request().isNavigationRequest() && route.request().method() === "GET";
    const response = await route.fetch({
      url: new URL(url.pathname + url.search, baseURL).href,
      maxRetries: navigation ? 1 : 0,
    });
    await route.fulfill({ response });
  });
  return async (path: string) => {
    await page.goto(origin + path);
    expect(await page.evaluate(() => [isSecureContext, typeof crypto.randomUUID])).toEqual([false, "undefined"]);
  };
}

// Disposable synthetic database only. The multiple viewports represent the
// same logged-in user, not separate concurrent login attempts.
import assert from "node:assert/strict";

export async function loopbackSession(browser, origin) {
  const url = new URL(origin);
  assert.equal(url.hostname, "127.0.0.1");
  assert.equal(url.protocol, "http:");
  const context = await browser.newContext();
  try {
    const login = await context.request.post(url.origin + "/api/v1/auth/login", {
      data: { username: process.env.AUTOMEDIA_ADMIN_USERNAME, password: process.env.AUTOMEDIA_ADMIN_PASSWORD },
      maxRedirects: 0,
    });
    assert.equal(login.status(), 200);
    return await context.storageState();
  } finally {
    await context.close();
  }
}

import { expect, test, chromium, type BrowserContext } from "@playwright/test";
import { mkdtemp, rm } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { createGoFixture, loopbackPort } from "./go-fixture.mjs";

test("勾选记住登录，更换 Go 进程并重开浏览器仍保留登录", {tag:"@pr-smoke"}, async () => {
  const fixture = await createGoFixture(await loopbackPort());
  const profile = await mkdtemp(join(tmpdir(), "automedia-browser-profile-"));
  let session: BrowserContext | undefined;
  const open = async () => {
    const ctx = await chromium.launchPersistentContext(profile, {
      headless:true, serviceWorkers:"block", proxy:{ server:"http://127.0.0.1:9", bypass:"127.0.0.1" },
    });
    await ctx.route("**/*", r => new URL(r.request().url()).origin === fixture.origin ? r.continue() : r.abort());
    return ctx;
  };
  const entry = fixture.origin + "/system/config/account";
  try {
    await fixture.start();
    session = await open();
    const page = await session.newPage();
    await page.goto(entry);
    const remember = page.getByRole("checkbox", {name:/记住登录/});
    await expect(remember).not.toBeChecked();
    await page.getByLabel("用户名",{exact:true}).fill("ci-member");
    await page.getByLabel("密码",{exact:true}).fill("ci-browser-fixture-only");
    await remember.check();
    await page.getByRole("button",{name:"登录",exact:true}).click();
    await expect(page.getByRole("heading",{name:"登录账号"})).toBeVisible();
    const cookie = (await session.cookies()).find(c=>c.name === "automedia_session");
    expect(cookie?.expires).toBeGreaterThan(Date.now()/1000 + 29*86400);
    await session.close(); session = undefined;
    await fixture.stop();
    // Fresh OS process, same disposable SQLite directory, same URL, no login replay.
    await fixture.start();
    session = await open();
    const next = await session.newPage();
    const loginPosts: string[] = [];
    next.on("request", r => { if (r.method() === "POST" && r.url().endsWith("/auth/login")) loginPosts.push(r.method()); });
    await next.goto(entry);
    await expect(next.getByRole("heading",{name:"登录账号"})).toBeVisible();
    await expect(next.getByLabel("用户名",{exact:true})).toHaveValue("ci-member");
    expect((await (await session.request.get(fixture.origin+"/api/v1/auth/session")).json()).authenticated).toBe(true);
    expect(loginPosts).toEqual([]);
  } finally {
    try { await session?.close(); }
    finally { try { await fixture.dispose(); } finally { await rm(profile,{recursive:true,force:true}); } }
  }
});

// Local acceptance only. Never reuse an installed/personal browser profile.
import { chromium, expect } from "@playwright/test";
import assert from "node:assert/strict";
const [origin, profile] = process.argv.slice(2);
assert.equal(new URL(origin).hostname, "127.0.0.1");
const original = "fixture-console-initial", replacement = "fixture-console-revised";
let session, other;
const openContext = async (suffix, width) => {
  const context = await chromium.launchPersistentContext(profile + suffix, {
    viewport: { width, height: 840 }, headless: true, args: ["--disable-background-networking"],
  });
  await context.route("**/*", route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
  return context;
};
async function signIn(page, user, password, remember, ok=true) {
  await page.getByLabel("用户名", {exact:true}).fill(user);
  await page.getByLabel("密码", {exact:true}).fill(password);
  const rememberBox = page.getByRole("checkbox", {name:/记住登录/});
  await expect(rememberBox).not.toBeChecked();
  if (remember) await rememberBox.check();
  await page.getByRole("button", {name:"登录",exact:true}).click();
  if (ok) await expect(page.getByRole("heading", {name:"登录账号"})).toBeVisible();
  else await expect(page.getByRole("alert")).toContainText("用户名或密码错误");
}
try {
  session = await openContext("-desktop", 1440);
  let page = await session.newPage();
  const url = origin + "/system/config/account";
  await page.goto(url);
  await signIn(page,"fixture",original,true);
  assert((await session.cookies()).find(c=>c.name==="automedia_session").expires > Date.now()/1000 + 29*86400);
  await session.close();
  session = await openContext("-desktop", 1440);
  page = await session.newPage();
  await page.goto(url);
  await expect(page.getByLabel("用户名",{exact:true})).toHaveValue("fixture");
  await expect(page.getByRole("heading",{name:"登录账号"})).toBeVisible();

  other = await openContext("-mobile", 390);
  const mobile = await other.newPage();
  await mobile.goto(url);
  await signIn(mobile,"fixture",original,false);
  assert.equal((await other.cookies()).find(c=>c.name==="automedia_session").expires,-1);
  await expect(mobile.getByRole("combobox",{name:"配置项"})).toHaveValue("account");
  assert(await mobile.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  // Saving a wrong current password must keep the working session, the entered
  // username and a clear inline reason. The actual write then signs all devices out.
  await page.getByLabel("用户名",{exact:true}).fill("fixture-new");
  await page.getByLabel("当前密码").fill("fixture-incorrect");
  await page.getByLabel("新密码（可选）",{exact:true}).fill(replacement);
  await page.getByLabel("确认新密码").fill(replacement);
  await page.getByRole("button",{name:"保存并重新登录"}).click();
  await expect(page.getByRole("alert")).toContainText("当前密码不正确");
  await page.getByLabel("当前密码").fill(original);
  await page.getByRole("button",{name:"保存并重新登录"}).click();
  await expect(page.getByText("账号已更新，请重新登录。")).toBeVisible();
  await mobile.reload();
  await expect(mobile.getByRole("button",{name:"登录",exact:true})).toBeVisible();
  await signIn(mobile,"fixture",original,false,false);
  await signIn(mobile,"fixture-new",replacement,true);
  // One simulated transport failure followed by an actual successful session
  // response must not present the password form or require re-entry.
  await mobile.route("**/api/v1/auth/session", r=>r.abort(),{times:1});
  await mobile.reload();
  await expect(mobile.getByRole("heading",{name:"正在重新连接"})).toBeVisible();
  await expect(mobile.getByRole("heading",{name:"登录账号"})).toBeVisible();
  assert(!await mobile.getByRole("button",{name:"登录",exact:true}).count());
  assert(!await mobile.evaluate(([a,b])=>Object.entries(localStorage).some(([,v])=>v.includes(a)||v.includes(b)),[original,replacement]));
  console.log("PASS desktop + mobile: default off, remember/reopen, settings, validation, multi-device revocation, old/new credentials, transport recovery, no horizontal overflow.");
} finally {
  if (other) await other.close();
  if (session) await session.close();
}

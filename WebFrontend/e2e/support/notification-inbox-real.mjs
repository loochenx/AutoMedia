// Verify the notice response actually consumed by the shell, not a substitute
// mock or a second API request. Unread receipts and actionable decisions can differ.
import assert from "node:assert/strict";
import { expect } from "@playwright/test";

export async function loginAndCheckNotices(page, origin, expectedSubjects) {
  await page.getByLabel("用户名",{exact:true}).fill("automedia");
  await page.getByLabel("密码",{exact:true}).fill("automedia");
  const [response] = await Promise.all([
    page.waitForResponse(r => r.url() === origin + "/api/v1/notifications" && r.request().method() === "GET" && r.status() === 200),
    page.getByRole("button",{name:"登录",exact:true}).click(),
  ]);
  const notices = await response.json();
  assert.equal(notices.decisionInbox, true);
  assert.equal(notices.unread, expectedSubjects.length);
  assert.equal(notices.total, expectedSubjects.length);
  assert.deepEqual(notices.items.filter(n=>n.unread).map(n=>n.jobId).sort(), [...expectedSubjects].sort());
}

export async function openNoticeInbox(page, origin, unread, pending) {
  await expect(page).toHaveURL(origin+"/jobs/inbox?scope=all");
  await page.getByRole("button",{name:`通知，${unread} 条未读`,exact:true}).click();
  const panel=page.getByRole("dialog",{name:"通知",exact:true});
  await expect(panel.getByRole("region",{name:"历史通知"}).getByRole("button")).toHaveCount(unread);
  await panel.getByRole("button",{name:`待我处理 · 全部 ${pending} 项`,exact:true}).click();
  await expect(panel).not.toBeVisible();
  await expect(page).toHaveURL(origin+"/jobs/inbox");
}

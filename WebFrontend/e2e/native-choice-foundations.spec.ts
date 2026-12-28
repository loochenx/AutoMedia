import { expect, test, type Locator } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

async function choiceBox(control: Locator) {
  return control.evaluate(el => {
    const input = el as HTMLInputElement, label = input.labels![0];
    const box = el.getBoundingClientRect(), hit = label.getBoundingClientRect();
    return { width: box.width, height: box.height, labelHeight: hit.height,
      leftOffset: box.left - hit.left, centerOffset: Math.abs(box.top + box.height / 2 - hit.top - hit.height / 2) };
  });
}
for (const width of [320, 390, 1440]) {
  test(`${width}px：洗版范围保留原生选组、紧邻标签、禁用按钮可读，无默认外框`, async ({page}, info) => {
    await installMobileFixtures(page);
    await page.setViewportSize({width, height:844});
    await page.route("**/api/v1/upgrade-assets", r => r.fulfill({json:[{
      id:"fixture-choice", path:"合成-S01E01.strm",ownership:"system",identity:{kind:"tv",tmdb_id:14,season:1,episode:1},
    }]}));
    await page.goto("/library/upgrades?work=tv-14&season=1");
    const full = page.getByRole("radio",{name:/本季全部/}), partial = page.getByRole("radio",{name:/指定集/});
    const group = page.getByRole("group",{name:"洗版范围"}), preview=page.getByRole("button",{name:"预览洗版"});
    await expect(full).toBeChecked();
    const box=await choiceBox(full);
    const frame=await group.evaluate(el=> {
      const cs=getComputedStyle(el); return { border:cs.borderTopWidth,padding:cs.paddingInlineStart,minWidth:cs.minInlineSize };
    });
    const disabled=await preview.evaluate(el=>{
      const cs=getComputedStyle(el);
      const lum=(rgb:string)=> {
        const [r,g,b]=rgb.match(/[\d.]+/g)!.map(Number).map(n=>n/255).map(c=>c<=.04045?c/12.92:((c+.055)/1.055)**2.4);
        return .2126*r+.7152*g+.0722*b;
      };
      const fg=lum(cs.color), bg=lum(cs.backgroundColor);
      return {opacity:cs.opacity,contrast:(Math.max(fg,bg)+.05)/(Math.min(fg,bg)+.05),height:el.getBoundingClientRect().height,background:cs.backgroundColor};
    });
    await info.attach("metrics",{body:JSON.stringify({width,box,frame,disabled}),contentType:"application/json"});
    await group.scrollIntoViewIfNeeded();
    await info.attach("wash-scope",{body:await page.screenshot(),contentType:"image/png"});
    expect(box.width).toBeLessThanOrEqual(20);
    expect(box.height).toBeGreaterThanOrEqual(14);
    expect(box.leftOffset).toBeLessThanOrEqual(4);
    expect(box.centerOffset).toBeLessThanOrEqual(2);
    expect(box.labelHeight).toBeGreaterThanOrEqual(44);
    expect(frame).toEqual({border:"0px",padding:"0px",minWidth:"0px"});
    await expect(preview).toBeDisabled();
    expect(disabled.opacity).toBe("1"); expect(disabled.contrast).toBeGreaterThanOrEqual(4.5);
    expect(disabled.height).toBeGreaterThanOrEqual(44);
    await full.focus(); await full.press("ArrowDown");
    await expect(partial).toBeFocused(); await expect(partial).toBeChecked();
    await expect(partial).toHaveCSS("outline-style","solid");
    const episode=page.getByRole("checkbox",{name:"合成-S01E01.strm"});
    await episode.focus(); await episode.press("Space"); await expect(episode).toBeChecked();
    expect((await choiceBox(episode)).width).toBeLessThanOrEqual(20);
    await page.getByLabel("目标分辨率").selectOption("1080");
    await expect(preview).toBeEnabled();
    expect(await preview.evaluate(el=>getComputedStyle(el).backgroundColor)).not.toBe(disabled.background);
    expect(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });
}

test("订阅偏好和登录复选框：原生文字标签可切换，分组不加第二层框", async ({page}) => {
  await installMobileFixtures(page);
  await page.goto("/subscriptions/sub-1");
  await page.getByText("订阅设置与资源状态",{exact:true}).click();
  await page.getByText("高级选源偏好",{exact:true}).click();
  const quality=page.getByRole("group",{name:"画质与编码"});
  const hdr=quality.getByRole("checkbox",{name:"HDR",exact:true});
  await expect(quality).toHaveCSS("border-top-width","0px");
  await hdr.focus(); await hdr.press("Space"); await expect(hdr).toBeChecked();
  expect((await choiceBox(hdr)).width).toBeLessThanOrEqual(20);
  await page.route("**/api/v1/auth/session",r=>r.fulfill({json:{authenticated:false}}));
  await page.reload();
  const remember=page.getByRole("checkbox",{name:/记住登录/});
  await expect(remember).not.toBeChecked();
  const box=await choiceBox(remember);
  expect(box.width).toBeLessThanOrEqual(20); expect(box.labelHeight).toBeGreaterThanOrEqual(44);
  await page.getByText("记住登录（30 天）",{exact:true}).click(); await expect(remember).toBeChecked();
  await expect(page.getByRole("button",{name:"登录",exact:true})).toHaveCSS("min-height","48px");
});

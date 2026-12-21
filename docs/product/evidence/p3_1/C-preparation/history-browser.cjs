const { chromium } = require("playwright");
const fs = require("node:fs");
const path = require("node:path");

(async () => {
  const [url, jobA, jobB, output] = process.argv.slice(2);
  const browser = await chromium.launch({ headless: true, args: ["--disable-background-networking", "--disable-component-update"] });
  const errors = [], remote = [];
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1100 }, serviceWorkers: "block" });
    page.setDefaultTimeout(15000);
    page.on("pageerror", e => errors.push(e.name));
    await page.route("**/*", route => {
      const host = new URL(route.request().url()).hostname;
      if (host === "127.0.0.1" || host === "localhost" || host === "") return route.continue();
      remote.push(host);
      return route.abort();
    });
    const sidebar = page.getByTestId("stSidebar");
    const history = () => sidebar.getByRole("button", { name: "اجراهای من", exact: true }).click();
    await page.goto(url, { waitUntil: "domcontentloaded" });
    await history();
    await page.getByRole("combobox", { name: "انتخاب اجرا" }).waitFor();
    await page.getByText("اجراهای گردش‌کار قبلی", { exact: true }).click();
    await page.getByRole("button", { name: "باز کردن اجرا", exact: true }).click();
    await page.getByRole("button", { name: "دریافت گزارش", exact: true }).waitFor();
    await page.screenshot({path: path.join(output, "C-history-A.png"), fullPage: true});
    await page.getByText("جزئیات فنی و رویدادها", { exact: true }).click();
    await page.getByText(jobA, { exact: true }).waitFor();
    await page.screenshot({path: path.join(output, "C-history-A-identity.png"), fullPage: true});
    await history();
    await page.getByRole("combobox", { name: "انتخاب اجرا" }).click();
    await page.getByRole("option").filter({hasText: jobB.slice(0, 8)}).click();
    await page.getByRole("button", { name: "مشاهدهٔ اجرا", exact: true }).click();
    await page.getByRole("tab", {name: "گزارش", exact: true}).click();
    await page.getByText("گزارش ذخیره‌شده", {exact: true}).waitFor();
    await page.getByText("شناسه و محیط اجرا", { exact: true }).click();
    await page.getByText(jobB, { exact: true }).waitFor();
    await page.screenshot({path: path.join(output, "C-history-B.png"), fullPage: true});
    if (errors.length || remote.length) throw Error("Unexpected browser errors or remote traffic");
    fs.writeFileSync(path.join(output, "C-browser.json"), JSON.stringify({
      status: "PASS", historyOpenedFromUI: [jobA, jobB], pageErrors: errors.length, remoteRequestsBlocked: remote.length,
      screenshots: ["C-history-A.png", "C-history-A-identity.png", "C-history-B.png"]
    }, null, 2));
  } finally { await browser.close(); }
})().catch(err => { console.error(err.message); process.exitCode = 1; });

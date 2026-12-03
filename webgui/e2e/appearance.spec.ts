import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { gotoSection } from "./fixtures";

const brand = (page: Page) =>
  page.evaluate(() => document.documentElement.style.getPropertyValue("--acc-brand"));

const LOGO = {
  name: "logo.svg",
  mimeType: "image/svg+xml",
  buffer: Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><rect width="32" height="32" fill="#0b6"/></svg>'),
};

test("appearance: the deck's look by default — dark, Summit red, the ACC mark", async ({ page }) => {
  await gotoSection(page, "settings/appearance");
  await expect(page.locator("html")).toHaveClass(/pf-v6-theme-dark/);
  expect(await brand(page)).toBe("#ee0000");
  await expect(page.locator(".acc-brand__mark")).toBeVisible();
});

test("appearance: a palette and light mode apply at once and survive a reload", async ({ page }) => {
  await gotoSection(page, "settings/appearance");
  // A PatternFly selectable card: the whole card is the click target.
  await page.locator("#palette-teal").click();
  await page.getByRole("button", { name: "Light" }).click();
  expect(await brand(page)).toBe("#0d9488");
  await expect(page.locator("html")).not.toHaveClass(/pf-v6-theme-dark/);

  await page.reload();
  expect(await brand(page)).toBe("#0d9488");

  await page.getByRole("button", { name: "Back to the default look" }).click();
  expect(await brand(page)).toBe("#ee0000");
});

test("appearance: the logo — the server's for everyone on a cluster, this browser's on the edge", async ({
  page,
  browser,
}, testInfo) => {
  const cluster = testInfo.project.name === "cluster";
  await gotoSection(page, "settings/appearance");
  await expect(page.getByText(cluster ? /Kept by the server for everyone/ : /Kept in this browser only/)).toBeVisible();
  await page.locator('input[type="file"]').setInputFiles(LOGO);
  await expect(page.locator(".acc-brand .acc-brand__logo")).toBeVisible();

  // Another person: a fresh browser, nothing in its localStorage.
  const other = await browser.newPage({ baseURL: testInfo.project.use.baseURL });
  await gotoSection(other, "overview");
  if (cluster) await expect(other.locator(".acc-brand .acc-brand__logo")).toBeVisible();
  else await expect(other.locator(".acc-brand__mark")).toBeVisible();
  await other.close();

  // The colours stay each person's own: resetting them leaves the shared logo.
  await page.getByRole("button", { name: "Back to the default look" }).click();
  if (cluster) {
    await expect(page.locator(".acc-brand .acc-brand__logo")).toBeVisible();
    await page.getByRole("button", { name: "Remove logo" }).click();
  }
  await expect(page.locator(".acc-brand__mark")).toBeVisible();
});

test("appearance: a file that is not an image is refused with the reason", async ({ page }) => {
  await gotoSection(page, "settings/appearance");
  await page.locator('input[type="file"]').setInputFiles({
    name: "notes.txt",
    mimeType: "text/plain",
    buffer: Buffer.from("hello"),
  });
  await expect(page.getByText("notes.txt: use a PNG, JPEG, SVG or WebP image.")).toBeVisible();
  await expect(page.locator(".acc-brand__mark")).toBeVisible();
});

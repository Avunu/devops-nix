import {existsSync} from "node:fs";
import {expect, test} from "@playwright/test";

test("the page opens under its public name @prod", async ({page}) => {
  await page.goto("/");
  await expect(page.getByRole("heading", {name: "Hello from the loopback"})).toBeVisible();
  expect(new URL(page.url()).hostname).toBe("example.test");
  expect(existsSync(new URL("../.auth/state.json", import.meta.url))).toBe(true);
});

test("the test process reaches it too @prod", async ({request}) => {
  const response = await request.get("/api.json");
  expect(response.ok()).toBe(true);
  expect(await response.json()).toEqual({host: "example.test"});
});

test("a blocked host is never reached @prod", async ({page}) => {
  await page.goto("/");
  await page.waitForLoadState("load");
  expect(await page.evaluate(() => (window as {tracked?: boolean}).tracked)).toBeUndefined();
});

test("fails, and is not for production", async () => {
  expect(1).toBe(2);
});

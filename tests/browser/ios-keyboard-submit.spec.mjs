import { expect, test } from "@playwright/test";
import { openPreview } from "./preview.mjs";

test("starts compiling the Swift app while the renderer and asset index are still loading", async ({ page }, info) => {
  const path = info.project.name.endsWith("-export") ? "/" : "/?app=ios";
  await page.addInitScript(() => {
    const compileStreaming = WebAssembly.compileStreaming;
    globalThis.swiftCompilationStarted = false;
    WebAssembly.compileStreaming = (response, ...args) => {
      if (response instanceof Response && new URL(response.url).pathname.endsWith("/pkg/ios/App.wasm")) {
        globalThis.swiftCompilationStarted = true;
      }
      return compileStreaming(response, ...args);
    };
  });
  let releaseAssets;
  const assetsGate = new Promise((resolve) => { releaseAssets = resolve; });
  const rendererWasm = "**/pkg/pilotclaw_engine_bg.wasm";
  const imageIndex = "**/pkg/ios/images.json";
  for (const asset of [rendererWasm, imageIndex]) {
    await page.route(asset, async (route) => {
      await assetsGate;
      await route.continue();
    });
  }

  try {
    await Promise.all([
      page.waitForRequest(rendererWasm),
      page.waitForRequest(imageIndex),
      page.waitForRequest("**/pkg/ios/App.wasm", { timeout: 10_000 }),
      page.goto(path, { waitUntil: "domcontentloaded" }),
    ]);
    await expect.poll(() => page.evaluate(() => globalThis.swiftCompilationStarted)).toBe(true);
  } finally {
    releaseAssets();
  }

  await expect(page.getByRole("textbox", { name: "Email" })).toBeVisible({ timeout: 15_000 });
});

test("uses keyboard hints and submits text and secure fields through the correct scope", async ({ page }, info) => {
  const path = info.project.name.endsWith("-export") ? "/" : "/?app=ios";
  const email = page.getByRole("textbox", { name: "Email" });
  await openPreview(page, email, path);
  await expect(email).toHaveAttribute("inputmode", "email");
  await expect(email).toHaveAttribute("enterkeyhint", "go");

  await email.fill("sample@example.com");
  await email.press("Enter");
  await expect(page.getByText("sample@example.com", { exact: true })).toBeVisible();
  await expect(page.getByText("form", { exact: true })).toBeVisible();

  const pin = page.getByLabel("PIN", { exact: true });
  await expect(pin).toHaveAttribute("inputmode", "numeric");
  await expect(pin).toHaveAttribute("enterkeyhint", "done");
  await pin.fill("1234");
  await pin.press("Enter");
  await expect(page.getByText("PIN entered", { exact: true })).toBeVisible();
  await expect(page.getByText("form · form", { exact: true })).toBeVisible();

  const tags = page.getByRole("textbox", { name: "Tags" });
  await tags.fill("SwiftUI");
  await tags.press("Enter");
  await expect(page.getByText("form · form · tags", { exact: true })).toBeVisible();
});

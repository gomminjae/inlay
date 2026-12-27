import { expect, test } from "@playwright/test";
import { fileURLToPath } from "node:url";

const fixture = (path) => fileURLToPath(new URL(`../../examples/${path}`, import.meta.url));
const pathInput = (page) => page.getByLabel("Local Xcode project or workspace");

async function openStudio(page) {
  await page.goto("/");
  await page.getByLabel("Project type").selectOption("xcode");
}

async function findTargets(page, path) {
  await pathInput(page).fill(path);
  await page.getByRole("button", { name: "Find app targets" }).click();
}

async function buildTarget(page, name) {
  const targets = page.getByLabel("App target");
  await expect(targets).toBeVisible();
  await targets.selectOption({ label: name });
  await page.getByRole("button", { name: "Build preview", exact: true }).click();
  await expect(page.getByRole("status").getByText("Preview built")).toBeVisible({ timeout: 310_000 });
}

test("selects an Xcode project's app target and copies the running preview to another page", async ({ page, context, baseURL }, info) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: baseURL });
  await openStudio(page);
  await findTargets(page, fixture("missing/Preview.xcodeproj"));
  await expect(page.getByRole("alert")).toContainText("existing local");
  await findTargets(page, fixture("xcode-preview/TargetPreview.xcodeproj"));
  await expect(page.getByLabel("App target").locator("option")).toHaveCount(4);
  await expect(page.getByRole("button", { name: "Build preview", exact: true })).toBeDisabled();
  await buildTarget(page, "FixturePreview");

  const preview = page.frameLocator("#preview");
  await expect(preview.getByRole("button", { name: "Switch fixture image" })).toBeVisible({ timeout: 25_000 });
  const previewURL = await page.getByLabel("Preview link", { exact: true }).inputValue();
  expect(new URL(previewURL).origin).not.toBe(new URL(baseURL).origin);
  const manifest = await page.request.get(new URL("pkg/ios/images.json", previewURL).href);
  expect(manifest.ok()).toBe(true);
  const { files } = await manifest.json();
  const alternate = files.find(({ name }) => name === "Resources/PreviewArt/Alternate");
  expect(alternate).toBeDefined();
  await page.getByRole("button", { name: "Copy link", exact: true }).click();
  await expect(page.getByText("Preview link copied")).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(previewURL);
  await page.getByRole("button", { name: "Copy embed code" }).click();
  await expect(page.getByText("Embed code copied")).toBeVisible();

  const consumer = await context.newPage();
  try {
    const embedCode = await page.evaluate(() => navigator.clipboard.readText());
    await consumer.goto(baseURL);
    await consumer.setContent(embedCode);
    const frame = consumer.frameLocator("iframe");
    const control = frame.getByRole("button", { name: "Switch fixture image" });
    await expect(control).toBeVisible({ timeout: 25_000 });
    const alternateImage = consumer.waitForResponse((response) => response.url().endsWith(alternate.path));
    await control.click();
    expect((await alternateImage).ok()).toBe(true);
  } finally {
    await consumer.close();
  }

  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
  const previewBox = await page.locator("#preview").boundingBox();
  const shareBox = await page.getByRole("region", { name: "Share preview" }).boundingBox();
  expect(previewBox.y).toBeLessThan(shareBox.y);
  await preview.getByRole("button", { name: "Switch fixture image" }).scrollIntoViewIfNeeded();
  await page.screenshot({ path: info.outputPath("studio-mobile.png"), fullPage: true });
});

test("runs a workspace app with dependencies in another Xcode project", async ({ page }, info) => {
  await page.setViewportSize({ width: 1280, height: 880 });
  await openStudio(page);
  await findTargets(page, fixture("xcode-dependencies/DependencyPreview.xcworkspace"));
  await page.getByLabel("GitHub Pages repository (optional)").fill("invalid Pages repository");
  await buildTarget(page, "WorkspacePreview");
  const preview = page.frameLocator("#preview");
  const advance = preview.getByRole("button", { name: "Advance to 1", exact: true });
  await advance.click({ timeout: 25_000 });
  await expect(preview.getByText("Score 1", { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath("studio-workspace.png"), fullPage: true });
});

test("uses the selected Pages repository for Expo and keeps the local link until deployment", async ({ page, baseURL }) => {
  const id = "a".repeat(32);
  const previewURL = new URL(`/site/inlay-previews/${id}/`, baseURL).href;
  const publicURL = `https://example.github.io/site/inlay-previews/${id}/`;
  const publishPath = `/api/previews/${id}/publish`;
  const statusPath = `/api/previews/${id}/publication`;
  let pushes = 0;
  let checks = 0;
  let publishRequests = 0;

  const repository = "https://github.com/example/site";
  const otherRepository = "example/other-site";
  await page.route("**/api/previews", (route) => {
    expect(route.request().postDataJSON().kind).toBe("expo");
    expect(route.request().postDataJSON().pagesRepository).toBe(repository);
    return route.fulfill({
      status: 201,
      json: {
        preview_url: previewURL,
        embed_url: previewURL,
        local_only: true,
        folder: "/tmp/preview",
        pages_repository: "example/site",
        pages_branch: "gh-pages",
        publish_url: publishPath,
      },
    });
  });
  await page.route(`**${publishPath}`, (route) => {
    publishRequests += 1;
    if (publishRequests === 1) {
      expect(route.request().postDataJSON()).toEqual({ pagesRepository: otherRepository });
      return route.fulfill({ status: 422, json: { error: "Build a new preview to change its destination." } });
    }
    expect(route.request().postDataJSON()).toEqual({ pagesRepository: repository });
    pushes += 1;
    return route.fulfill({ json: { embed_url: publicURL, status_url: statusPath } });
  });
  await page.route(`**${statusPath}`, (route) => {
    checks += 1;
    if (checks === 1) return route.fulfill({ json: { ready: false } });
    if (checks === 2) return route.fulfill({ status: 502, json: { error: "Status unavailable" } });
    return route.fulfill({ json: { ready: true, embed_url: publicURL } });
  });

  await page.goto("/");
  await page.getByLabel("Project type").selectOption("expo");
  await page.getByLabel("Local Expo project folder or GitHub repository URL").fill("/tmp/example-expo");
  const pagesRepository = page.getByLabel("GitHub Pages repository (optional)", { exact: true });
  await pagesRepository.fill(repository);
  await page.getByRole("button", { name: "Build preview", exact: true }).click();
  const link = page.getByLabel("Preview link", { exact: true });
  const embed = page.getByLabel("Embed code", { exact: true });
  const publish = page.getByRole("button", { name: "Publish to GitHub Pages" });
  const publicLink = page.getByRole("link", { name: "Open public preview" });
  await expect(link).toHaveValue(previewURL);

  await pagesRepository.fill("");
  await publish.click();
  await expect(pagesRepository).toBeFocused();
  expect(publishRequests).toBe(0);
  await pagesRepository.fill(otherRepository);
  await publish.click();
  await expect(page.getByRole("alert")).toContainText("Build a new preview to change its destination.");
  await expect(link).toHaveValue(previewURL);
  await expect(publicLink).toBeHidden();

  await pagesRepository.fill(repository);
  await publish.click();
  await expect(page.getByText("Waiting for the GitHub Pages link", { exact: false })).toBeVisible();
  await expect(publicLink).toBeHidden();
  const retry = page.getByRole("button", { name: "Check public link" });
  await expect(retry).toBeVisible();
  await expect(link).toHaveValue(previewURL);

  await retry.click();
  await expect(publicLink).toBeVisible();
  await expect(publicLink).toHaveAttribute("href", publicURL);
  await expect(link).toHaveValue(publicURL);
  expect(await embed.inputValue()).toContain(publicURL);
  expect(pushes).toBe(1);
  expect(checks).toBe(3);
});

test("creates a public Pages site on the displayed account and publishes the open Swift preview", async ({ page, baseURL }) => {
  let accountChecks = 0;
  let creations = 0;
  let builds = 0;
  const id = "c".repeat(32);
  const preview = new URL("/preview/index.html", baseURL).href;
  const publicURL = `https://example.github.io/preview-site/inlay-previews/${id}/index.html`;
  const publishPath = `/api/previews/${id}/publish`;
  const statusPath = `/api/previews/${id}/publication`;
  await page.route("**/api/pages/account", (route) => {
    accountChecks += 1;
    return accountChecks === 1
      ? route.fulfill({ status: 422, json: { error: "Sign into GitHub CLI." } })
      : route.fulfill({ json: { login: "example" } });
  });
  await page.route("**/api/pages/sites", (route) => {
    creations += 1;
    expect(route.request().postDataJSON()).toEqual({ owner: "example", name: "preview-site" });
    return creations === 1
      ? route.fulfill({ status: 422, json: { error: "example/preview-site was created. Try again." } })
      : route.fulfill({ status: 201, json: { repository: "example/preview-site" } });
  });
  await page.route("**/api/previews", (route) => {
    builds += 1;
    expect(route.request().postDataJSON().pagesRepository).toBeUndefined();
    return route.fulfill({
      status: 201,
      json: {
        preview_url: preview,
        embed_url: preview,
        folder: "/tmp/preview",
        local_only: true,
        publish_url: publishPath,
      },
    });
  });
  await page.route(`**${publishPath}`, (route) => {
    expect(route.request().postDataJSON()).toEqual({ pagesRepository: "example/preview-site" });
    return route.fulfill({ json: { embed_url: publicURL, status_url: statusPath } });
  });
  await page.route(`**${statusPath}`, (route) => route.fulfill({
    json: { ready: true, embed_url: publicURL },
  }));

  await page.goto("/");
  const repository = page.getByLabel("GitHub Pages repository (optional)");
  await repository.fill("example/unavailable-site");
  await page.getByRole("button", { name: "Build preview", exact: true }).click();
  const publish = page.getByRole("button", { name: "Publish to GitHub Pages" });
  const previewFrame = page.locator("#preview");
  const previewLink = page.getByLabel("Preview link", { exact: true });
  const localLink = `${preview}?width=390&height=560`;
  await expect(previewLink).toHaveValue(localLink);
  await expect(repository).toHaveValue("example/unavailable-site");
  await repository.fill("");
  await publish.click();
  await expect(repository).toBeFocused();
  await page.getByText("Set up a new Pages site").click();
  await expect(page.getByText("Sign into GitHub CLI.")).toBeVisible();
  await page.getByRole("button", { name: "Check GitHub account" }).click();
  await expect(page.getByText("Create a public repository under @example.")).toBeVisible();
  expect(creations).toBe(0);

  await page.getByLabel("New repository name").fill("preview-site");
  const create = page.getByRole("button", { name: "Create public Pages site" });
  await create.click();
  await expect(page.getByText("example/preview-site was created. Try again.")).toBeVisible();
  await create.click();
  await expect(page.getByText("Pages site connected.")).toBeVisible();
  await expect(repository).toHaveValue("example/preview-site");
  expect(creations).toBe(2);
  await expect(previewLink).toHaveValue(localLink);
  await publish.click();
  await expect(previewLink).toHaveValue(`${publicURL}?width=390&height=560`);
  await expect(previewFrame).toHaveAttribute("src", localLink);
  expect(builds).toBe(1);
});

test("shares each Expo page when its own public URL is ready", async ({ page, baseURL }) => {
  const id = "b".repeat(32);
  const local = new URL(`/${id}/`, baseURL).href;
  const publicURL = `https://example.github.io/site/inlay-previews/${id}/`;
  const publishPath = `/api/previews/${id}/publish`;
  const statusPath = `/api/previews/${id}/publication`;
  const encoded = "story/%ED%95%9C%EA%B8%80/";
  const ready = new Set([""]);
  let releaseExplore;
  let firstExploreCheck = true;
  const exploreCheck = new Promise((resolve) => { releaseExplore = resolve; });

  await page.route("**/api/previews", (route) => {
    expect(route.request().postDataJSON().pagesRepository).toBeUndefined();
    return route.fulfill({
      status: 201,
      json: {
        preview_url: local,
        embed_url: local,
        local_only: true,
        folder: "/tmp/preview",
        publish_url: publishPath,
        expo_pages: [
          { path: "explore/", label: "/explore" },
          { path: encoded, label: "/story/한글" },
        ],
      },
    });
  });
  await page.route(`**${publishPath}`, (route) => {
    expect(route.request().postDataJSON()).toEqual({ pagesRepository: "example/site" });
    return route.fulfill({ json: { embed_url: publicURL, status_url: statusPath } });
  });
  await page.route(`**${statusPath}`, async (route) => {
    const selected = route.request().postDataJSON().route;
    if (selected === "explore/" && firstExploreCheck) {
      firstExploreCheck = false;
      await exploreCheck;
    }
    return route.fulfill({ json: { ready: ready.has(selected), embed_url: publicURL + selected } });
  });
  await page.route(`${local}**`, (route) => route.fulfill({
    contentType: "text/html",
    body: "<!doctype html><title>Test page</title>",
  }));

  await page.goto("/");
  await page.getByLabel("Project type").selectOption("expo");
  await page.getByLabel("Local Expo project folder").fill("/tmp/demo");
  await page.getByRole("button", { name: "Build preview", exact: true }).click();

  const selector = page.getByLabel("Preview page");
  const link = page.getByLabel("Preview link", { exact: true });
  const frame = page.locator("#preview");
  const direct = page.getByRole("link", { name: "Open preview", exact: true });
  const publicLink = page.getByRole("link", { name: "Open public preview" });
  await expect(link).toHaveValue(local);
  await selector.selectOption({ label: "/explore" });
  await expect(frame).toHaveAttribute("src", local + "explore/");
  await expect(direct).toHaveAttribute("href", local + "explore/");
  await expect(link).toHaveValue(local + "explore/");

  await page.getByLabel("GitHub Pages repository (optional)").fill("example/site");
  const routeIs = (request, route) => request.url().endsWith(statusPath) && request.postDataJSON().route === route;
  const waiting = page.waitForRequest((request) => routeIs(request, "explore/"));
  await page.getByRole("button", { name: "Publish to GitHub Pages" }).click();
  await waiting;
  const storyPending = page.waitForResponse((response) => routeIs(response.request(), encoded));
  await selector.selectOption({ label: "/story/한글" });
  await storyPending;
  const oldPageReady = page.waitForResponse((response) => routeIs(response.request(), "explore/"));
  ready.add("explore/");
  releaseExplore();
  await oldPageReady;
  await expect(link).toHaveValue(local + encoded);
  await expect(publicLink).toBeHidden();
  ready.add(encoded);
  await expect(link).toHaveValue(publicURL + encoded, { timeout: 10000 });
  await expect(publicLink).toHaveAttribute("href", publicURL + encoded);
  expect(await page.getByLabel("Embed code", { exact: true }).inputValue()).toContain(publicURL + encoded);
  await expect(frame).toHaveAttribute("src", local + encoded);

  await selector.selectOption({ label: "/" });
  await expect(link).toHaveValue(publicURL);
  await expect(frame).toHaveAttribute("src", local);
});

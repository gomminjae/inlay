const example = `import SwiftUI

struct ContentView: View {
    @State private var count = 0

    var body: some View {
        VStack(spacing: 20) {
            Text("Preview counter")
                .font(.title.bold())
            Text("Taps: \\(count)")
            Button("Tap me") { count += 1 }
        }
        .padding()
    }
}
`;

const form = document.getElementById("build");
const kind = document.getElementById("kind");
const sample = document.getElementById("sample");
const source = document.getElementById("source");
const project = document.getElementById("project");
const xcodeProject = document.getElementById("xcode-project");
const xcodeTarget = document.getElementById("xcode-target");
const xcodeTargetField = document.getElementById("xcode-target-field");
const pagesFields = document.getElementById("pages-fields");
const pagesRepository = document.getElementById("pages-repository");
const pagesSetup = document.getElementById("pages-setup");
const pagesAccount = document.getElementById("pages-account");
const pagesAccountRetry = document.getElementById("pages-account-retry");
const newPagesFields = document.getElementById("new-pages-fields");
const newPagesName = document.getElementById("new-pages-name");
const createPagesSite = document.getElementById("create-pages-site");
const pagesSetupError = document.getElementById("pages-setup-error");
const submit = document.getElementById("submit");
const status = document.getElementById("status");
const error = document.getElementById("error");
const share = document.getElementById("share");
const embed = document.getElementById("embed");
const previewLink = document.getElementById("preview-link");
const expoPageField = document.getElementById("expo-page-field");
const expoPage = document.getElementById("expo-page");
const publish = document.getElementById("publish");
const checkPublicLink = document.getElementById("check-public-link");
const published = document.getElementById("published");
const open = document.getElementById("open");
const frame = document.getElementById("preview");
const empty = document.getElementById("empty");
const hosting = document.getElementById("hosting");
const folder = document.getElementById("folder");
const copyStatus = document.getElementById("copy-status");
let working = false;
let currentPreview;
let publication;
let pagesOwner;
let checkingAccount = false;

async function loadPublishingOptions() {
  try {
    const response = await fetch("/api/publishing");
    if (response.ok) pagesFields.hidden = !(await response.json()).select_repository;
  } catch {
    // Local previews can still be built if publishing options are unavailable.
  }
}

loadPublishingOptions();

function loadExample() {
  source.value = example;
}

loadExample();
sample.addEventListener("click", () => {
  loadExample();
  source.focus();
});

function updateProjectFields() {
  const isExpo = kind.value === "expo";
  const isXcode = kind.value === "xcode";
  const targetsLoaded = xcodeTarget.options.length > 0;
  document.getElementById("swift-fields").hidden = kind.value !== "swift";
  document.getElementById("expo-fields").hidden = !isExpo;
  document.getElementById("xcode-fields").hidden = !isXcode;
  xcodeTargetField.hidden = !targetsLoaded;
  source.disabled = working || kind.value !== "swift";
  sample.disabled = working;
  project.disabled = working || !isExpo;
  xcodeProject.disabled = working || !isXcode;
  xcodeTarget.disabled = working || !isXcode || !targetsLoaded;
  pagesRepository.disabled = working;
  newPagesName.disabled = working;
  createPagesSite.disabled = working || !pagesOwner;
  pagesAccountRetry.disabled = working;
  submit.textContent = isXcode && !targetsLoaded ? "Find app targets" : "Build preview";
  submit.disabled = working || (isXcode && targetsLoaded && !xcodeTarget.value);
  kind.disabled = working;
  publish.disabled = working;
}

function clearStatus() {
  error.hidden = true;
  status.textContent = "";
}

kind.addEventListener("change", () => {
  clearStatus();
  updateProjectFields();
});
xcodeProject.addEventListener("input", () => {
  xcodeTarget.replaceChildren();
  clearStatus();
  updateProjectFields();
});
xcodeTarget.addEventListener("change", () => {
  clearStatus();
  updateProjectFields();
});
pagesRepository.addEventListener("input", clearStatus);
updateProjectFields();

function setWorking(value) {
  working = value;
  updateProjectFields();
}

function showTargets(targets) {
  const duplicates = new Set();
  const names = new Set();
  for (const { name } of targets) {
    if (names.has(name)) duplicates.add(name);
    names.add(name);
  }
  xcodeTarget.replaceChildren();
  if (targets.length > 1) {
    const placeholder = new Option("Choose an app target", "", true, true);
    placeholder.disabled = true;
    xcodeTarget.add(placeholder);
  }
  for (const {name, project} of targets) {
    const label = duplicates.has(name) ? `${name} · ${project}` : name;
    const option = new Option(label, name);
    option.dataset.project = project;
    xcodeTarget.add(option);
  }
}

const width = 390;
const height = 560;

function previewURL(path, isExpo) {
  const url = new URL(path);
  if (!isExpo) {
    url.searchParams.set("width", width);
    url.searchParams.set("height", height);
  }
  return url.href;
}

function setEmbed(url, isExpo) {
  previewLink.value = previewURL(url, isExpo);
  const iframe = document.createElement("iframe");
  iframe.setAttribute("src", previewLink.value);
  iframe.setAttribute("title", "Interactive app preview");
  iframe.setAttribute("width", width);
  iframe.setAttribute("height", height);
  iframe.setAttribute("loading", "lazy");
  iframe.setAttribute("style", "max-width: 100%; border: 0");
  embed.value = iframe.outerHTML;
  copyStatus.textContent = "";
}

function updatePreviewLinks(preview) {
  const route = expoPage.value;
  const publicURL = publication?.preview === preview ? publication.readyLinks.get(route) : undefined;
  setEmbed(publicURL ?? new URL(route, preview.shareURL), preview.isExpo);
  published.hidden = !publicURL;
  if (publicURL) published.href = previewLink.value;
}

function showPreviewPage(preview) {
  const url = new URL(expoPage.value, preview.localURL);
  frame.src = previewURL(url, preview.isExpo);
  open.href = frame.src;
  updatePreviewLinks(preview);
}

expoPage.addEventListener("change", () => {
  showPreviewPage(currentPreview);
  if (publication?.preview === currentPreview) checkPublication(publication);
});

async function postJSON(url, body = {}) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

async function loadPagesAccount() {
  if (checkingAccount) return;
  checkingAccount = true;
  pagesOwner = undefined;
  pagesAccountRetry.hidden = true;
  newPagesFields.hidden = true;
  pagesSetupError.hidden = true;
  pagesAccount.textContent = "Checking GitHub account…";
  updateProjectFields();
  try {
    const { login } = await postJSON("/api/pages/account");
    pagesOwner = login;
    pagesAccount.textContent = `Create a public repository under @${login}.`;
    newPagesFields.hidden = false;
  } catch (failure) {
    pagesAccount.textContent = "Sign in with gh auth login, then check your account again.";
    pagesSetupError.textContent = failure.message;
    pagesSetupError.hidden = false;
    pagesAccountRetry.hidden = false;
  } finally {
    checkingAccount = false;
    updateProjectFields();
  }
}

pagesSetup.addEventListener("toggle", () => {
  if (pagesSetup.open) loadPagesAccount();
});
pagesAccountRetry.addEventListener("click", loadPagesAccount);
newPagesName.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    createPagesSite.click();
  }
});
createPagesSite.addEventListener("click", async () => {
  if (working || !pagesOwner) return;
  clearStatus();
  pagesSetupError.hidden = true;
  status.textContent = "Creating GitHub Pages site…";
  setWorking(true);
  try {
    const { repository } = await postJSON("/api/pages/sites", {
      owner: pagesOwner,
      name: newPagesName.value.trim(),
    });
    pagesRepository.value = repository;
    pagesSetup.open = false;
    status.textContent = "Pages site connected.";
  } catch (failure) {
    status.textContent = "";
    pagesSetupError.textContent = failure.message;
    pagesSetupError.hidden = false;
    pagesAccountRetry.hidden = false;
  } finally {
    setWorking(false);
    if (!pagesSetup.open) pagesRepository.focus();
  }
});

async function checkPublication(current) {
  const route = expoPage.value;
  const check = Symbol();
  current.check = check;
  const isCurrent = () => publication === current && current.check === check;
  checkPublicLink.hidden = true;
  if (current.readyLinks.has(route)) {
    hosting.textContent = "The public preview is ready to share.";
    return;
  }
  hosting.textContent = "Waiting for the GitHub Pages link. Copy link still copies the local address.";
  const deadline = performance.now() + 60_000;
  while (isCurrent()) {
    try {
      const result = await postJSON(current.statusURL, { route });
      if (!isCurrent()) return;
      if (result.ready) {
        current.readyLinks.set(route, result.embed_url);
        updatePreviewLinks(current.preview);
        hosting.textContent = "The public preview is ready to share.";
        return;
      }
    } catch {
      break;
    }
    if (performance.now() >= deadline) break;
    await new Promise((resolve) => setTimeout(resolve, 3_000));
  }
  if (isCurrent()) {
    hosting.textContent = "The public link hasn’t been confirmed yet. Check again when GitHub Pages finishes deploying.";
    checkPublicLink.hidden = false;
  }
}

checkPublicLink.addEventListener("click", () => checkPublication(publication));

async function publishPreview(result, preview) {
  if (working) return;
  const repository = pagesFields.hidden ? undefined : pagesRepository.value.trim();
  if (repository === "") {
    hosting.textContent = "Choose or create a GitHub Pages site, then publish this preview.";
    pagesRepository.focus();
    return;
  }
  setWorking(true);
  error.hidden = true;
  hosting.textContent = preview.isExpo && !result.pages_repository
    ? "Exporting and publishing this Expo preview for GitHub Pages…"
    : "Pushing this preview to GitHub Pages…";
  try {
    const { status_url } = await postJSON(result.publish_url, { pagesRepository: repository });
    publication = { statusURL: status_url, preview, readyLinks: new Map() };
    publish.hidden = true;
  } catch (failure) {
    hosting.textContent = "Publishing failed. Your local preview is still available.";
    error.textContent = failure.message;
    error.hidden = false;
    return;
  } finally {
    setWorking(false);
  }
  await checkPublication(publication);
}

function showPreview(result, isExpo) {
  const preview = { localURL: result.preview_url, shareURL: result.embed_url, isExpo };
  currentPreview = preview;
  const pages = isExpo ? result.expo_pages ?? [] : [];
  expoPage.replaceChildren(new Option("/", ""), ...pages.map(({ label, path }) => new Option(label, path)));
  expoPageField.hidden = pages.length === 0;
  publication = undefined;
  checkPublicLink.hidden = true;
  published.hidden = true;
  showPreviewPage(preview);
  frame.hidden = false;
  empty.hidden = true;
  publish.hidden = !result.publish_url;
  publish.onclick = result.publish_url ? () => publishPreview(result, preview) : null;
  if (result.pages_repository) {
    hosting.textContent = `Publish this export to ${result.pages_repository} (${result.pages_branch}) to get a public link.`;
  } else if (result.publish_url) {
    pagesFields.hidden = false;
    hosting.textContent = "This link stays local until GitHub Pages finishes deploying.";
  } else {
    hosting.textContent = result.local_only
      ? "This link stays local. Enter a GitHub Pages repository before building, or host the export at an HTTPS base URL."
      : "Host the export at the configured HTTPS URL before using this code.";
  }
  folder.textContent = `Export folder: ${result.folder}`;
  share.hidden = false;
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (working) return;
  const isExpo = kind.value === "expo";
  const isXcode = kind.value === "xcode";
  const discovery = isXcode && xcodeTarget.options.length === 0;
  const value = isXcode ? xcodeProject.value : isExpo ? project.value : source.value;
  const payload = { kind: kind.value, source: value };
  if (isExpo && !pagesFields.hidden && pagesRepository.value.trim()) {
    payload.pagesRepository = pagesRepository.value.trim();
  }
  if (isXcode && !discovery) {
    const selected = xcodeTarget.selectedOptions[0];
    if (!selected?.value) return;
    payload.target = selected.value;
    payload.targetProject = selected.dataset.project;
  }
  setWorking(true);
  error.hidden = true;
  status.textContent = discovery ? "Reading app targets…" : "Building and checking preview…";
  let focusTarget = false;
  let failureStatus = discovery ? "Could not read app targets" : "Build failed";
  try {
    const response = await fetch(discovery ? "/api/xcode/targets" : "/api/previews", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const result = await response.json();
    if (!response.ok) {
      const failures = {
        "publishing": "Could not connect GitHub Pages",
        "source": "Source import failed",
        "swift-build": "WebAssembly build failed",
        "first-screen": "First screen failed to render",
        "export": "Could not save the preview",
      };
      failureStatus = failures[result.phase] ?? failureStatus;
      throw new Error(result.error);
    }
    if (discovery) {
      showTargets(result.targets);
      status.textContent = result.targets.length > 1 ? "Choose an app target" : "";
      focusTarget = true;
    } else {
      showPreview(result, isExpo);
      status.textContent = "Preview built";
    }
  } catch (failure) {
    status.textContent = failureStatus;
    error.textContent = failure.message;
    error.hidden = false;
  } finally {
    setWorking(false);
    if (focusTarget) xcodeTarget.focus();
  }
});

async function copyField(field, label) {
  try {
    await navigator.clipboard.writeText(field.value);
    copyStatus.textContent = `${label} copied`;
  } catch {
    field.focus();
    field.select();
    copyStatus.textContent = `${label} selected`;
  }
}

document.getElementById("copy").addEventListener("click", () => copyField(embed, "Embed code"));
document.getElementById("copy-link").addEventListener("click", () => copyField(previewLink, "Preview link"));

"""Author a standalone preview using the local export command."""

import argparse
import base64
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from hashlib import sha256
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Optional
from urllib.parse import quote, unquote, urlsplit, urlunsplit
import uuid
import webbrowser


HOST = "127.0.0.1"
MAX_SOURCE_BYTES = 256 * 1024
MAX_REQUEST_BYTES = MAX_SOURCE_BYTES * 6 + 64
STUDIO = Path(__file__).resolve().parents[1] / "web/studio"
STUDIO_FILES = {
    "/": "index.html",
    "/studio.css": "studio.css",
    "/studio.js": "studio.js",
}
EXPO_CLI = Path("node_modules/expo/bin/cli")
PAGES_DIRECTORY = "inlay-previews"
GITHUB_MAX_FILE_BYTES = 100 * 1024 * 1024
ENTRY_POINT = """import SwiftUI

@main
struct StudioPreview: App {
    var body: some Scene {
        WindowGroup { ContentView() }
    }
}
"""


class PreviewError(Exception):
    """An error that can be displayed beside the source."""

    def __init__(self, message, *, phase=None):
        super().__init__(message)
        self.phase = phase


class SwiftBuildCache:
    def __init__(self, directory):
        self.directory = directory
        self.input = None
        self.path = None

    def select(self, input_key):
        if input_key != self.input:
            if self.path is not None:
                shutil.rmtree(self.path, ignore_errors=True)
            self.path = tempfile.mkdtemp(dir=self.directory)
            self.input = input_key

    def discard(self):
        # A timed-out Swift compiler may still hold files open in this directory.
        self.input = None
        self.path = None


def github_raw_url(link):
    try:
        url = urlsplit(link)
    except ValueError as error:
        raise PreviewError("Paste the URL of a public GitHub .swift file.") from error
    parts = [unquote(part) for part in url.path[1:].split("/")]
    if url.scheme != "https":
        raise PreviewError("Use an https:// URL for a public GitHub .swift file.")
    if url.netloc == "github.com" and len(parts) >= 5 and parts[2] == "blob":
        parts.pop(2)
    elif url.netloc != "raw.githubusercontent.com" or len(parts) < 4:
        raise PreviewError("Paste the URL of a public GitHub .swift file.")
    if not parts[-1].endswith(".swift") or any(
        part in ("", ".", "..") or "/" in part or "\\" in part for part in parts
    ):
        raise PreviewError("Choose a .swift file inside the GitHub repository.")
    return "https://raw.githubusercontent.com/" + "/".join(quote(part, safe="") for part in parts)


def github_repo_url(link):
    try:
        url = urlsplit(link)
    except ValueError:
        url = None
    if url and url.scheme == "https" and url.netloc.lower() == "github.com":
        match = re.fullmatch(r"/([a-zA-Z0-9-]+)/([a-zA-Z0-9_.-]+)/?", url.path)
        if match:
            owner, repo = match.groups()
            repo = repo.removesuffix(".git")
            if repo not in ("", ".", ".."):
                return f"https://github.com/{owner}/{repo}.git"
    raise PreviewError("Enter an HTTPS URL for a public GitHub repository, such as https://github.com/owner/repo.")


def swift_source(value):
    source = value.strip()
    if source.startswith(("https://", "http://")):
        url = github_raw_url(source)
        try:
            download = subprocess.run(
                [
                    "curl", "--disable", "--fail", "--silent", "--show-error",
                    "--proto", "=https", "--max-time", "15",
                    "--max-filesize", str(MAX_SOURCE_BYTES), "--", url,
                ],
                capture_output=True,
                timeout=20,
                check=False,
            )
        except FileNotFoundError:
            raise PreviewError("Install curl to load source from GitHub.") from None
        except (OSError, subprocess.TimeoutExpired):
            raise PreviewError("Could not reach GitHub. Try again.") from None
        if download.returncode == 63:
            raise PreviewError("Choose a Swift source file under 256 KB.")
        if download.returncode:
            raise PreviewError("Could not read that GitHub file. Check that the file and repository are public.")
        try:
            source = download.stdout.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise PreviewError("The source file must contain UTF-8 Swift text.") from None
    if not source.strip():
        raise PreviewError("Paste Swift code or a public GitHub .swift link.")
    try:
        size = len(source.encode("utf-8"))
    except UnicodeEncodeError:
        raise PreviewError("The source file must contain UTF-8 Swift text.") from None
    if size > MAX_SOURCE_BYTES:
        raise PreviewError("Choose a Swift source file under 256 KB.")
    return source


def stage_source(source, directory):
    has_entry_point = re.search(r"(?m)^\s*@(?:main|UIApplicationMain)\b", source)
    if not has_entry_point:
        if not re.search(r"(?m)^\s*import\s+SwiftUI\b", source):
            source = 'import SwiftUI\n#sourceLocation(file: "Source.swift", line: 1)\n' + source
        (directory / "PreviewApp.swift").write_text(ENTRY_POINT, encoding="utf-8")
    (directory / "Source.swift").write_text(source, encoding="utf-8")


def run_inlay_json(command, *, timeout, description, swift_build=None):
    environment = (
        {**os.environ, "INLAY_STUDIO_SWIFT_BUILD": swift_build.path}
        if swift_build is not None else None
    )
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace",
            timeout=timeout, check=False, env=environment,
        )
    except subprocess.TimeoutExpired:
        if swift_build is not None:
            swift_build.discard()
        raise PreviewError(f"{description} timed out. Try again.") from None
    except OSError as error:
        raise PreviewError(f"Could not start Inlay. {error}") from error
    try:
        report = json.loads(result.stdout)
    except ValueError:
        report = None
    if result.returncode:
        if isinstance(report, dict) and isinstance(report.get("diagnostics"), list):
            diagnostics = "\n".join(str(line) for line in report["diagnostics"])
            if len(diagnostics) > 10_000:
                omission = "\n\n[Additional diagnostics omitted]\n\n"
                head = diagnostics[:8_000 - len(omission)]
                tail = diagnostics[-2_000:]
                head = head.rpartition("\n")[0] or head
                tail = tail.partition("\n")[2] or tail
                diagnostics = head + omission + tail
            raise PreviewError(diagnostics or f"{description} failed.", phase=report.get("phase"))
        logs = (result.stderr + result.stdout).strip()
        raise PreviewError(logs[-10000:] or f"{description} failed.")
    if report is None:
        raise PreviewError(f"{description} returned an unreadable result.")
    return report


def export_ios(executable, project, destination, *, target=None, target_project=None, swift_build=None):
    command = [executable, "export", project, destination, "--json"]
    if target is not None:
        command += ["--target", target]
    if target_project is not None:
        command += ["--target-project", target_project]
    run_inlay_json(command, timeout=300, description="The preview build", swift_build=swift_build)


def export_source(executable, source, destination, *, swift_build=None):
    if swift_build is not None:
        swift_build.select(("swift",))
    with tempfile.TemporaryDirectory(prefix="preview-source-") as scratch:
        stage_source(source, Path(scratch))
        export_ios(executable, scratch, destination, swift_build=swift_build)


def xcode_input(value, *, suffixes=(".xcodeproj", ".xcworkspace")):
    if sys.platform != "darwin":
        raise PreviewError("Open the studio on macOS to build Xcode projects.")
    try:
        if isinstance(value, str) and value.strip():
            project = Path(value.strip()).expanduser().resolve(strict=True)
            if project.suffix in suffixes and project.is_dir():
                return project
    except (OSError, ValueError, RuntimeError):
        pass
    raise PreviewError("Enter the path to an existing local " + " or ".join(suffixes) + ".")


def xcode_targets(executable, source):
    project = xcode_input(source)
    targets = run_inlay_json([executable, "targets", project], timeout=30, description="Reading app targets")
    if not targets:
        raise PreviewError("This Xcode input has no app targets. Choose a project or workspace that contains an app.")
    return targets


def expo_project(value):
    try:
        project = Path(value.strip()).expanduser().resolve(strict=True)
        if value.strip() and (project / "package.json").is_file():
            if not (project / EXPO_CLI).is_file():
                raise PreviewError("Install the Expo project's dependencies in that folder, then try again.")
            return project
    except (OSError, RuntimeError, ValueError):
        pass
    raise PreviewError("Enter the path to a local Expo project folder containing package.json.")


def run_project_command(command, project, timeout, description, env, *, input_text=None):
    try:
        result = subprocess.run(
            command,
            cwd=project,
            env={**os.environ, **env},
            input=input_text,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise PreviewError(f"{description} timed out. Try again.") from None
    except FileNotFoundError:
        program = command[0]
        requirement = {"node": "Node.js", "npm": "Node.js", "gh": "GitHub CLI"}.get(program, program)
        raise PreviewError(f"Install {requirement} and make sure {program} is on the studio's PATH.") from None
    if result.returncode:
        logs = (result.stdout + result.stderr).strip()
        raise PreviewError(f"{description} failed.\n{logs[-10000:]}".strip())
    return result.stdout


def run_expo(project, arguments, timeout):
    return run_project_command(
        ["node", str(EXPO_CLI), *arguments], project, timeout, "Expo",
        {"CI": "1", "NODE_ENV": "production"},
    )


def configure_expo(project, base_path):
    try:
        config = json.loads(run_expo(project, ["config", "--json"], timeout=30))
    except json.JSONDecodeError:
        raise PreviewError("Expo did not return a valid app configuration.") from None
    web = config.get("web") or {}
    if web.get("bundler") not in (None, "metro"):
        raise PreviewError("Set web.bundler to metro in the Expo app configuration.")
    config.pop("_internal", None)
    config["web"] = {**web, "bundler": "metro"}
    if web.get("output") == "server":
        config["web"]["output"] = "static"
    config["experiments"] = {**(config.get("experiments") or {}), "baseUrl": base_path}
    # Expo prefers dynamic configuration over app.config.json.
    for extension in ("ts", "mts", "cts", "js", "mjs", "cjs", "json"):
        (project / f"app.config.{extension}").unlink(missing_ok=True)
    (project / "app.config.json").write_text(json.dumps({"expo": config}), encoding="utf-8")


class ExpoPageHTML(HTMLParser):
    def __init__(self, base_path):
        super().__init__()
        self.bundle_prefix = f"{base_path}/_expo/static/js/"
        self.loads_bundle = False

    def handle_starttag(self, tag, attrs):
        if tag == "script" and any(
            name == "src" and url and url.startswith(self.bundle_prefix) for name, url in attrs
        ):
            self.loads_bundle = True


def prepare_expo_pages(export, base_path):
    pages = {}
    for directory, subdirectories, filenames in os.walk(export):
        folder = Path(directory)
        subdirectories[:] = [
            name for name in subdirectories
            if not name.startswith(".") and not (folder / name).is_symlink()
            and (folder != export or name not in {"_expo", "assets", "server"})
        ]
        for filename in filenames:
            source = folder / filename
            if (
                source.suffix != ".html" or source.is_symlink() or not source.is_file()
                or filename.startswith(".") or filename in {"+not-found.html", "_sitemap.html", "404.html"}
            ):
                continue
            page = folder if filename == "index.html" else source.with_suffix("")
            if page == export or page.is_symlink():
                continue
            relative = page.relative_to(export)
            if any(part.startswith("[") and part.endswith("]") for part in relative.parts):
                continue
            # A directory page survives hosts that do not rewrite /page to page.html.
            index = page / "index.html"
            if page.exists() and (not page.is_dir() or index.is_symlink()):
                continue
            parser = ExpoPageHTML(base_path)
            parser.feed(source.read_text(encoding="utf-8", errors="replace"))
            if not parser.loads_bundle:
                continue
            if source != index:
                if index.exists():
                    continue
                page.mkdir(exist_ok=True)
                shutil.copyfile(source, index)
            route = "/".join(quote(part, safe="") for part in relative.parts) + "/"
            pages[route] = "/" + relative.as_posix()
    return [{"path": route, "label": pages[route]} for route in sorted(pages)]


def publish_expo(staged_project, destination, base_path):
    try:
        with tempfile.TemporaryDirectory(prefix=".inlay-expo-", dir=destination.parent) as staging:
            staged_export = Path(staging).resolve() / "web"
            configure_expo(staged_project, base_path)
            run_expo(
                staged_project,
                ["export", "--platform", "web", "--output-dir", str(staged_export)],
                timeout=300,
            )
            server_manifest = staged_export / "server" / "_expo" / "routes.json"
            if (
                staged_export.is_symlink() or not (staged_export / "index.html").is_file()
                or server_manifest.is_file()
            ):
                raise PreviewError("Expo must produce a static web export with an index.html at its root.")
            pages = prepare_expo_pages(staged_export, base_path)
            staged_export.rename(destination)
            return pages
    except OSError as error:
        raise PreviewError(f"Could not stage the Expo preview. {error}") from error


def stage_local_expo(project, scratch, output):
    staged_project = scratch / project.name
    excluded = {scratch, output} - {project}

    def ignore(directory, names):
        return {".git", ".expo"}.intersection(names) | {
            path.name for path in excluded if path.parent == Path(directory)
        }

    try:
        shutil.copytree(project, staged_project, symlinks=True, ignore=ignore)
    except OSError as error:
        raise PreviewError(f"Could not copy the Expo project. {error}") from error
    return staged_project


def stage_github_expo(link, root):
    url = github_repo_url(link)
    project = root / "app"
    run_project_command(
        [
            "git", "-c", "credential.helper=", "-c", f"core.hooksPath={os.devnull}",
            "clone", "--depth", "1", "--no-tags", "--template=", "--", url, str(project),
        ],
        root,
        120,
        "GitHub checkout",
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
        },
    )
    if not (project / "package.json").is_file() or not any(
        (project / lockfile).is_file() for lockfile in ("package-lock.json", "npm-shrinkwrap.json")
    ):
        raise PreviewError("Use an Expo repository with package.json and an npm lockfile at its root.")
    run_project_command(
        ["npm", "ci", "--include=dev", "--ignore-scripts", "--no-audit", "--no-fund"],
        project, 300, "Expo dependency installation", {"CI": "1"},
    )
    return expo_project(str(project))


@dataclass
class ExpoDraft:
    directory: Path
    project: Path
    routes: frozenset[str]
    exports: dict[str, Path] = field(default_factory=dict)

    def for_pages(self, preview_id, base_path):
        if base_path not in self.exports:
            staging = Path(tempfile.mkdtemp(prefix="pages-", dir=self.directory))
            destination = staging / preview_id
            try:
                pages = publish_expo(self.project, destination, base_path)
                if not self.routes.issubset(page["path"] for page in pages):
                    raise PreviewError("Expo generated different pages for this site. Build a new preview with the site selected.")
            except PreviewError:
                shutil.rmtree(staging, ignore_errors=True)
                raise
            self.exports[base_path] = destination
        return self.exports[base_path]


def export_expo(source, destination, base_path, *, draft_directory=None):
    workspace = (
        nullcontext(draft_directory) if draft_directory is not None
        else tempfile.TemporaryDirectory(prefix="inlay-expo-project-")
    )
    with workspace as scratch:
        scratch = Path(scratch).resolve()
        source = source.strip()
        project = (
            stage_github_expo(source, scratch) if source.startswith(("http://", "https://"))
            else stage_local_expo(expo_project(source), scratch, destination.parent)
        )
        pages = publish_expo(project, destination, base_path)
        draft = (
            ExpoDraft(scratch, project, frozenset(page["path"] for page in pages))
            if draft_directory is not None else None
        )
        return pages, draft


@dataclass(frozen=True)
class PagesSite:
    repository: str
    branch: str
    source_path: str
    base_url: str

    @property
    def mount_path(self):
        return urlsplit(self.base_url).path


@dataclass(frozen=True)
class PublishedPage:
    size: int
    digest: bytes

    @classmethod
    def from_bytes(cls, content):
        return cls(len(content), sha256(content).digest())


@dataclass(frozen=True)
class PagesPreview:
    site: Optional[PagesSite]
    path: str
    expo_routes: tuple[str, ...] = ()
    expo_draft: Optional[ExpoDraft] = None
    published_pages: Optional[dict[str, PublishedPage]] = None


def github_api(endpoint, description, *, method="GET", payload=None):
    command = ["gh", "api", "--hostname", "github.com", endpoint]
    options = {}
    if payload is not None:
        command.extend(["--method", method, "--input", "-"])
        options["input_text"] = json.dumps(payload)
    raw = run_project_command(command, None, 30, description, {"GH_PROMPT_DISABLED": "1"}, **options)
    try:
        response = json.loads(raw)
        if isinstance(response, dict):
            return response
    except ValueError:
        pass
    raise PreviewError(f"{description} returned an invalid response.")


def github_account():
    account = github_api("user", "Reading the signed-in GitHub account")
    login = account.get("login")
    if not isinstance(login, str) or not re.fullmatch(r"[a-zA-Z0-9-]+", login):
        raise PreviewError("GitHub did not return a valid account name.")
    return login


def github_pages_site(repository):
    repository = repository.strip()
    if re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", repository):
        repository = f"https://github.com/{repository}"
    try:
        remote = github_repo_url(repository)
    except PreviewError:
        raise PreviewError("Enter a GitHub Pages repository as owner/repo or its GitHub URL.") from None
    repository = urlsplit(remote).path[1:].removesuffix(".git")
    config = github_api(f"repos/{repository}/pages", "Reading GitHub Pages settings")
    try:
        source = config.get("source") or {}
        if (
            config.get("build_type") == "workflow" or not config.get("public")
            or source.get("path") not in ("/", "/docs")
            or not isinstance(source.get("branch"), str) or not source["branch"]
        ):
            raise PreviewError("Use a public GitHub Pages site configured to deploy from a branch.")
        site_url = https_base(config["html_url"])
    except (ValueError, TypeError, KeyError, AttributeError, argparse.ArgumentTypeError):
        raise PreviewError("GitHub Pages did not return a valid HTTPS site URL.") from None
    return PagesSite(repository, source["branch"], source["path"], f"{site_url}{PAGES_DIRECTORY}/")


def create_pages_file(repository, branch, path, content):
    endpoint = f"repos/{repository}/contents/{path}"
    description = f"Creating {path} in {repository}"
    try:
        github_api(endpoint, description, method="PUT", payload={
            "message": f"Initialize {path} for Inlay",
            "content": base64.b64encode(content).decode("ascii"),
            "branch": branch,
        })
    except PreviewError as error:
        # A retry can find a file created before the previous response was lost.
        try:
            existing = github_api(f"{endpoint}?ref={quote(branch, safe='')}", f"Reading {path}")
        except PreviewError:
            raise error from None
        if existing.get("type") != "file":
            raise error


def create_pages_site(name, expected_owner, created_repositories):
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", name):
        raise PreviewError("Use 1–100 letters, digits, periods, hyphens or underscores for the repository name.")
    if name in (".", "..") or name.lower().endswith(".git"):
        raise PreviewError("Choose a different repository name.")
    owner = github_account()
    if owner != expected_owner:
        raise PreviewError("The GitHub account changed. Check the signed-in account and try again.")
    repository = f"{owner}/{name}"
    key = repository.lower()
    if key not in created_repositories:
        created = github_api("user/repos", "Creating the public repository", method="POST", payload={
            "name": name,
            "description": "Interactive previews published with Inlay",
            "private": False,
            "auto_init": True,
        })
        full_name = created.get("full_name")
        branch = created.get("default_branch")
        if (
            not isinstance(full_name, str) or full_name.lower() != key or created.get("private") is not False
            or not isinstance(branch, str) or not branch
        ):
            raise PreviewError("GitHub returned unexpected repository settings. Check your GitHub repositories.")
        created_repositories[key] = (full_name, branch)
    repository, branch = created_repositories[key]
    try:
        create_pages_file(repository, branch, ".nojekyll", b"\n")
        create_pages_file(
            repository, branch, "index.html",
            b'<!doctype html><html lang="en"><meta charset="utf-8"><title>Inlay previews</title>'
            b'<h1>Inlay previews</h1><p>Open an individual preview using its shared link.</p></html>\n',
        )
        try:
            github_api(f"repos/{repository}/pages", "Enabling GitHub Pages", method="POST", payload={
                "build_type": "legacy",
                "source": {"branch": branch, "path": "/"},
            })
        except PreviewError as error:
            try:
                site = github_pages_site(repository)
            except PreviewError:
                raise error from None
        else:
            site = github_pages_site(repository)
        if site.branch != branch or site.source_path != "/":
            raise PreviewError("The GitHub Pages publishing source differs from this setup.")
    except PreviewError as error:
        raise PreviewError(f"{repository} was created. Select Create public Pages site again to retry.\n{error}") from error
    return site


def pages_git(directory, *arguments):
    return run_project_command(
        [
            "git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
            "-c", f"core.hooksPath={os.devnull}", *arguments,
        ],
        directory, 120, "GitHub Pages Git command", {"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"},
    )


def read_published_pages(directory, routes):
    directory = directory.resolve()
    pages = {}
    for route in ("", *routes):
        index = directory / unquote(route) / "index.html"
        if index.is_symlink() or not index.is_file() or not index.resolve().is_relative_to(directory):
            raise PreviewError(f"The published preview is missing a regular index.html for /{unquote(route)}.")
        pages[route] = PublishedPage.from_bytes(index.read_bytes())
    return pages


def publish_to_pages(site, export, *, routes=()):
    if github_pages_site(site.repository) != site:
        raise PreviewError("The GitHub Pages settings changed. Reconnect the repository and rebuild the preview.")
    if export.is_symlink() or not (export / "index.html").is_file():
        raise PreviewError("Build a preview before publishing to GitHub Pages.")
    try:
        for directory, dirs, files in os.walk(export):
            folder = Path(directory)
            if any(name.casefold() == ".git" or (folder / name).is_symlink() for name in dirs + files):
                raise PreviewError("A GitHub Pages export cannot contain symbolic links or Git metadata.")
            for name in files:
                asset = folder / name
                if asset.stat().st_size > GITHUB_MAX_FILE_BYTES:
                    raise PreviewError(f"{asset.relative_to(export)} exceeds GitHub's 100 MiB file limit.")
        with tempfile.TemporaryDirectory(prefix="inlay-pages-") as scratch:
            checkout = Path(scratch) / "site"
            pages_git(
                Path(scratch), "clone", "--depth", "1", "--filter=blob:none", "--no-checkout", "--no-tags", "--template=",
                "--branch", site.branch, "--", f"https://github.com/{site.repository}.git", str(checkout),
            )
            site_path = site.source_path.rstrip("/")
            preview_path = f"{site_path}/{PAGES_DIRECTORY}"
            # Include the ancestor entries so the same checks can detect symbolic links.
            site_entries = (site_path, f"!{site_path}/*") if site_path else ()
            pages_git(
                checkout, "sparse-checkout", "set", "--no-cone", "--", *site_entries,
                f"{site_path}/.nojekyll", preview_path, f"!{preview_path}/*", f"{preview_path}/{export.name}",
            )
            pages_git(checkout, "checkout", "--quiet", site.branch)
            root = checkout / site.source_path.lstrip("/")
            marker = root / ".nojekyll"
            if root.is_symlink() or marker.is_symlink() or not marker.is_file():
                raise PreviewError("Add a .nojekyll file to the GitHub Pages publishing folder for static previews.")
            parent = root / PAGES_DIRECTORY
            destination = parent / export.name
            if parent.is_symlink() or destination.is_symlink():
                raise PreviewError("The GitHub Pages preview folder cannot be a symbolic link.")
            index = destination / "index.html"
            if index.is_symlink():
                raise PreviewError("The GitHub Pages preview index cannot be a symbolic link.")
            if index.is_file():
                # A previous push may have succeeded before Studio received the response.
                return read_published_pages(destination, routes)
            parent.mkdir(exist_ok=True)
            shutil.copytree(export, destination, symlinks=True)
            published_pages = read_published_pages(destination, routes)
            pages_git(checkout, "add", "--force", "--", destination.relative_to(checkout).as_posix())
            pages_git(checkout, "commit", "-m", f"Publish Inlay preview {export.name}")
            pages_git(checkout, "push", "origin", f"HEAD:refs/heads/{site.branch}")
            return published_pages
    except OSError as error:
        raise PreviewError(f"Could not prepare the GitHub Pages export. {error}") from error


def public_preview_ready(url, page):
    try:
        result = subprocess.run(
            [
                "curl", "--disable", "--fail", "--silent", "--proto", "=https",
                "--max-time", "5", "--max-filesize", str(max(1, page.size)),
                "--header", "Cache-Control: no-cache", "--write-out", "\n%{http_code}", "--", url,
            ],
            capture_output=True, timeout=7, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return (
        result.returncode == 0 and result.stdout.endswith(b"\n200")
        and len(result.stdout) == page.size + 4
        and PublishedPage.from_bytes(memoryview(result.stdout)[:-4]) == page
    )


class PreviewFiles(SimpleHTTPRequestHandler):
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".wasm": "application/wasm"}

    def __init__(self, *args, mount_path, pages_previews, **kwargs):
        self.mount_path = unquote(mount_path)
        self.pages_previews = pages_previews
        super().__init__(*args, **kwargs)

    def translate_path(self, path):
        decoded = unquote(urlsplit(path).path)
        # Expo requests the selected site's asset paths from the local preview too.
        for segment in decoded.split("/"):
            preview = self.pages_previews.get(segment)
            if preview and preview.site:
                relative_path = decoded.removeprefix(unquote(preview.site.mount_path))
                if relative_path.partition("/")[0] == segment:
                    return super().translate_path("/" + quote(relative_path))
        if self.mount_path != "/" and decoded.startswith(self.mount_path):
            path = "/" + quote(decoded[len(self.mount_path):])
        return super().translate_path(path)

    def send_head(self):
        directory = Path(self.directory)
        file = Path(self.translate_path(self.path)).resolve()
        try:
            parts = file.relative_to(directory).parts
        except ValueError:
            parts = ()
        if not parts or not re.fullmatch(r"[a-f0-9]{32}", parts[0]):
            self.send_error(404)
            return None
        if (
            len(parts) > 1 and not file.suffix and not (file / "index.html").is_file()
            and "text/html" in self.headers.get("Accept", "")
        ):
            build = directory / parts[0]
            if (build / "_expo" / "static").is_dir():
                page = file.with_suffix(".html")
                if not page.is_file() and not file.exists():
                    page = build / "index.html"
                if page.is_file() and page.resolve().is_relative_to(build):
                    self.path = "/" + quote(page.relative_to(directory).as_posix())
        return super().send_head()

    def copyfile(self, source, outputfile):
        try:
            super().copyfile(source, outputfile)
        except (BrokenPipeError, ConnectionResetError):
            # Leaving a preview can cancel asset requests already in flight.
            self.close_connection = True

    def list_directory(self, path):
        self.send_error(404)
        return None


class StudioHandler(SimpleHTTPRequestHandler):
    def __init__(
        self, *args, executable, output, preview_origin, public_base, mount_path, build_lock, pages, pages_previews,
        pages_creation, swift_build=None, preview_workspace=None, **kwargs,
    ):
        self.executable = executable
        self.output = output
        self.preview_origin = preview_origin
        self.public_base = public_base
        self.mount_path = mount_path
        self.build_lock = build_lock
        self.pages = pages
        self.pages_previews = pages_previews
        self.swift_build = swift_build
        self.preview_workspace = preview_workspace
        self.pages_creation = pages_creation
        super().__init__(*args, directory=STUDIO, **kwargs)

    def do_GET(self):
        if self.path == "/api/publishing":
            if self.headers.get("Host") != f"{HOST}:{self.server.server_port}":
                self.reply(403, error="Open the studio from its local address.")
                return
            self.reply(200, select_repository=self.pages is None and self.public_base is None)
            return
        self.serve_studio(super().do_GET)

    def do_HEAD(self):
        self.serve_studio(super().do_HEAD)

    def serve_studio(self, serve):
        requested = STUDIO_FILES.get(urlsplit(self.path).path)
        if requested is None:
            self.send_error(404)
            return
        self.path = "/" + requested
        serve()

    def do_POST(self):
        publication = re.fullmatch(r"/api/previews/([a-f0-9]{32})/(publish|publication)", self.path)
        pages_setup = self.path in ("/api/pages/account", "/api/pages/sites")
        if self.path not in ("/api/previews", "/api/xcode/targets") and not (publication or pages_setup):
            self.send_error(404)
            return
        local_host = f"{HOST}:{self.server.server_port}"
        if self.headers.get("Host") != local_host or self.headers.get("Origin") != f"http://{local_host}":
            self.reply(403, error="Open the studio from its local address.")
            return
        if self.headers.get_content_type() != "application/json":
            self.reply(415, error="The studio accepts JSON requests.")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_REQUEST_BYTES:
                raise ValueError()
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError()
        except ValueError:
            self.reply(400, error="Send a valid JSON request.")
            return
        if publication:
            preview_id, action = publication.groups()
            if action == "publish":
                self.publish_preview(preview_id, payload.get("pagesRepository", ""))
            else:
                self.check_publication(preview_id, payload.get("route", ""))
            return
        if pages_setup:
            if self.pages is not None or self.public_base is not None:
                self.reply(409, error="Restart Studio without a preset hosting destination to create a Pages site.")
                return
            if self.path == "/api/pages/account":
                try:
                    self.reply(200, login=github_account())
                except PreviewError as error:
                    self.reply(422, error=str(error))
            else:
                self.setup_pages_site(payload)
            return
        if self.path == "/api/xcode/targets":
            try:
                self.reply(200, targets=xcode_targets(self.executable, payload.get("source")))
            except PreviewError as error:
                self.reply(422, error=str(error))
            return
        self.build_preview(payload)

    def setup_pages_site(self, payload):
        if not self.build_lock.acquire(blocking=False):
            self.reply(409, error="Wait for the current Studio operation to finish.")
            return
        try:
            site = create_pages_site(payload.get("name"), payload.get("owner"), self.pages_creation)
            self.reply(201, repository=site.repository)
        except PreviewError as error:
            self.reply(422, error=str(error))
        finally:
            self.build_lock.release()

    def build_preview(self, payload):
        try:
            kind = payload.get("kind", "swift")
            value = payload.get("source")
            if kind not in ("swift", "expo", "xcode") or not isinstance(value, str):
                raise ValueError()
        except ValueError:
            self.reply(400, error="Enter Swift source, an Xcode project, or an Expo project.")
            return
        repository = payload.get("pagesRepository", "")
        if not isinstance(repository, str):
            self.reply(400, error="Enter a GitHub Pages repository as owner/repo or its GitHub URL.", phase="publishing")
            return
        if not self.build_lock.acquire(blocking=False):
            self.reply(409, error="Wait for the current build or publication to finish.")
            return
        draft_directory = None
        try:
            site = self.pages
            if repository.strip():
                if self.pages or self.public_base:
                    raise PreviewError("Studio already has a publishing destination from its launch options.", phase="publishing")
                try:
                    site = github_pages_site(repository)
                except PreviewError as error:
                    raise PreviewError(str(error), phase="publishing") from error
            preview_id = uuid.uuid4().hex
            destination = self.output / preview_id
            expo_pages = []
            expo_draft = None
            if kind == "expo":
                path = f"{preview_id}/"
                mount_path = site.mount_path if site else self.mount_path
                base_path = mount_path + preview_id
                preview_url = self.preview_origin + base_path[1:] + "/"
                if site is None and self.public_base is None:
                    draft_directory = Path(tempfile.mkdtemp(prefix="expo-", dir=self.preview_workspace))
                expo_pages, expo_draft = export_expo(value, destination, base_path, draft_directory=draft_directory)
            else:
                path = f"{preview_id}/index.html"
                preview_url = self.preview_origin + path
                if kind == "xcode":
                    target = payload.get("target")
                    if not isinstance(target, str) or not target.strip():
                        raise PreviewError("Choose an Xcode app target.")
                    project = xcode_input(value)
                    target_project = (
                        xcode_input(payload["targetProject"], suffixes=(".xcodeproj",))
                        if "targetProject" in payload else None
                    )
                    if self.swift_build is not None:
                        self.swift_build.select(("xcode", project, target_project, target))
                    export_ios(
                        self.executable, project, destination, target=target, target_project=target_project,
                        swift_build=self.swift_build,
                    )
                else:
                    export_source(self.executable, swift_source(value), destination, swift_build=self.swift_build)
            pages = {}
            if site or self.public_base is None:
                self.pages_previews[preview_id] = PagesPreview(
                    site, path, expo_routes=tuple(page["path"] for page in expo_pages), expo_draft=expo_draft,
                )
                pages["publish_url"] = f"/api/previews/{preview_id}/publish"
                if site:
                    pages.update(pages_repository=site.repository, pages_branch=site.branch)
        except (PreviewError, OSError) as error:
            if draft_directory is not None:
                shutil.rmtree(draft_directory, ignore_errors=True)
            self.reply(422, error=str(error), phase=getattr(error, "phase", None))
            return
        finally:
            self.build_lock.release()
        self.reply(
            201,
            preview_url=preview_url,
            embed_url=self.public_base + path if self.public_base else preview_url,
            local_only=not self.public_base,
            folder=str(destination),
            expo_pages=expo_pages,
            **pages,
        )

    def publish_preview(self, preview_id, repository):
        if not isinstance(repository, str):
            self.reply(400, error="Enter a GitHub Pages repository as owner/repo or its GitHub URL.")
            return
        if not self.build_lock.acquire(blocking=False):
            self.reply(409, error="Wait for the current build or publication to finish.")
            return
        try:
            preview = self.pages_previews.get(preview_id)
            if preview is None:
                self.reply(404, error="Build this preview in the current Studio session before publishing it.")
                return
            site = preview.site
            if repository.strip():
                selected = github_pages_site(repository)
                if site is not None and site != selected:
                    raise PreviewError(
                        f"This preview is connected to {site.repository}. Build a new preview to change its destination."
                    )
                site = selected
            if site is None:
                raise PreviewError("Choose or create a GitHub Pages site before publishing this preview.")
            if preview.published_pages is None:
                export = self.output / preview_id
                if preview.expo_draft is not None:
                    export = preview.expo_draft.for_pages(preview_id, site.mount_path + preview_id)
                pages = publish_to_pages(site, export, routes=preview.expo_routes)
                self.pages_previews[preview_id] = replace(preview, site=site, expo_draft=None, published_pages=pages)
                if preview.expo_draft is not None:
                    shutil.rmtree(preview.expo_draft.directory, ignore_errors=True)
        except PreviewError as error:
            self.reply(422, error=str(error))
            return
        except OSError as error:
            self.reply(422, error=f"Could not prepare the preview for GitHub Pages. {error}")
            return
        finally:
            self.build_lock.release()
        self.reply(
            200,
            embed_url=site.base_url + preview.path,
            status_url=f"/api/previews/{preview_id}/publication",
        )

    def check_publication(self, preview_id, route):
        preview = self.pages_previews.get(preview_id)
        if preview is None or preview.site is None or preview.published_pages is None:
            self.reply(404, error="Publish this preview before checking its public link.")
            return
        if not isinstance(route, str) or route not in preview.published_pages:
            self.reply(404, error="Choose a page that was included in this preview.")
            return
        url = preview.site.base_url + preview.path + route
        if public_preview_ready(url, preview.published_pages[route]):
            self.reply(200, ready=True, embed_url=url)
        else:
            self.reply(200, ready=False)

    def reply(self, status, **data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def https_base(value):
    try:
        url = urlsplit(value)
        url.port
    except ValueError:
        raise argparse.ArgumentTypeError("Use a valid HTTPS base URL.") from None
    if (
        url.scheme != "https" or not url.hostname or url.username or url.password
        or url.query or url.fragment or any(character.isspace() for character in value)
    ):
        raise argparse.ArgumentTypeError("Use an HTTPS base URL without credentials, a query, or a fragment.")
    return urlunsplit(("https", url.netloc, url.path.rstrip("/") + "/", "", ""))


def main():
    parser = argparse.ArgumentParser(prog="inlay studio", description=__doc__)
    parser.add_argument("executable", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=8787, help="Authoring port (default: 8787).")
    parser.add_argument("--output", type=Path, default=Path("dist/previews"), help="Directory for exported previews.")
    hosting = parser.add_mutually_exclusive_group()
    hosting.add_argument("--base-url", type=https_base, help="HTTPS URL where the output directory will be hosted.")
    hosting.add_argument("--pages", metavar="OWNER/REPO", help="Publish previews to an existing GitHub Pages site.")
    parser.add_argument("--no-open", action="store_true", help="Print the authoring URL without opening a browser.")
    args = parser.parse_args()
    if not 0 < args.port <= 65535:
        parser.error("--port must be between 1 and 65535.")
    try:
        pages = github_pages_site(args.pages) if args.pages else None
    except PreviewError as error:
        parser.error(str(error))
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    hosting_base = pages.base_url if pages else args.base_url
    mount_path = urlsplit(hosting_base).path if hosting_base else "/"
    pages_previews = {}
    preview_handler = partial(PreviewFiles, directory=output, mount_path=mount_path, pages_previews=pages_previews)
    with tempfile.TemporaryDirectory(prefix="inlay-studio-") as preview_workspace, ThreadingHTTPServer(
        (HOST, 0), preview_handler,
    ) as previews:
        handler = partial(
            StudioHandler,
            executable=args.executable,
            output=output,
            preview_origin=f"http://{HOST}:{previews.server_port}/",
            public_base=args.base_url,
            mount_path=mount_path,
            build_lock=threading.Lock(),
            pages=pages,
            pages_previews=pages_previews,
            swift_build=SwiftBuildCache(preview_workspace),
            preview_workspace=preview_workspace,
            pages_creation={},
        )
        with ThreadingHTTPServer((HOST, args.port), handler) as studio:
            threading.Thread(target=previews.serve_forever, daemon=True).start()
            url = f"http://{HOST}:{studio.server_port}/"
            print(f"Preview studio: {url}\nExports: {output}", flush=True)
            if not args.no_open:
                threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
            try:
                studio.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                previews.shutdown()


if __name__ == "__main__":
    main()

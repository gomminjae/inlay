from argparse import ArgumentTypeError
from base64 import b64decode
from contextlib import ExitStack
from functools import partial
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired, check_output
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from scripts.preview_studio import (
    EXPO_CLI,
    GITHUB_MAX_FILE_BYTES,
    HOST,
    PreviewError,
    PreviewFiles,
    PublishedPage,
    PagesSite,
    StudioHandler,
    SwiftBuildCache,
    create_pages_site,
    expo_project,
    export_ios,
    export_expo,
    github_raw_url,
    github_repo_url,
    github_pages_site,
    https_base,
    pages_git,
    prepare_expo_pages,
    public_preview_ready,
    publish_expo,
    publish_to_pages,
    stage_github_expo,
    stage_source,
    xcode_targets,
)


class PreviewSourceTests(unittest.TestCase):
    def test_lists_targets_through_the_local_xcode_bundle(self):
        with TemporaryDirectory() as directory:
            project = Path(directory).resolve() / "Two app targets.xcworkspace"
            project.mkdir()
            targets = [{"name": "Preview", "project": str(project.parent / "App.xcodeproj")}]
            with patch("scripts.preview_studio.sys.platform", "darwin"):
                with patch("scripts.preview_studio.subprocess.run", return_value=CompletedProcess([], 0, json.dumps(targets), "")) as run:
                    self.assertEqual(xcode_targets("inlay", str(project)), targets)
                self.assertEqual(run.call_args.args[0], ["inlay", "targets", project])

    def test_ios_export_reports_the_failed_stage_without_a_second_build(self):
        report = {"passed": False, "phase": "swift-build", "diagnostics": ["Unsupported API"]}
        with patch("scripts.preview_studio.subprocess.run", return_value=CompletedProcess([], 1, json.dumps(report), "")) as run:
            with self.assertRaisesRegex(PreviewError, "Unsupported API") as error:
                export_ios("inlay", "Demo.xcworkspace", "preview", target="App", target_project="App.xcodeproj")
        run.assert_called_once()
        self.assertEqual(error.exception.phase, "swift-build")
        self.assertEqual(run.call_args.args[0], [
            "inlay", "export", "Demo.xcworkspace", "preview", "--json",
            "--target", "App", "--target-project", "App.xcodeproj",
        ])

    def test_ios_export_keeps_the_first_error_in_long_diagnostics(self):
        first_error = "DatePicker.swift:60:42: error: cannot find type 'UIDatePicker' in scope"
        report = {
            "passed": False,
            "phase": "swift-build",
            "diagnostics": [
                first_error,
                *[f"ViewTypes.swift:{number}: error: additional compiler diagnostic" for number in range(300)],
                "error: Build failed",
            ],
        }
        result = CompletedProcess([], 1, json.dumps(report), "")
        with patch("scripts.preview_studio.subprocess.run", return_value=result):
            with self.assertRaises(PreviewError) as error:
                export_ios("inlay", "Demo.xcworkspace", "preview", target="App")
        self.assertIn(first_error, str(error.exception))
        self.assertIn("error: Build failed", str(error.exception))
        self.assertIn("diagnostics omitted", str(error.exception))
        self.assertLessEqual(len(str(error.exception)), 10_000)

    def test_studio_reuses_the_active_target_cache_and_discards_it_after_timeout(self):
        with TemporaryDirectory() as directory:
            cache = SwiftBuildCache(directory)
            target = ("xcode", "Demo.xcworkspace", None, "App")
            cache.select(target)
            initial = Path(cache.path)
            cache.select(target)
            self.assertEqual(Path(cache.path), initial)
            cache.select(("swift",))
            self.assertFalse(initial.exists())

            timed_out = Path(cache.path)
            with patch("scripts.preview_studio.subprocess.run", side_effect=TimeoutExpired("inlay", 300)) as run:
                with self.assertRaisesRegex(PreviewError, "timed out"):
                    export_ios("inlay", "SwiftSource", "preview", swift_build=cache)
            self.assertEqual(run.call_args.kwargs["env"]["INLAY_STUDIO_SWIFT_BUILD"], str(timed_out))
            cache.select(("swift",))
            self.assertNotEqual(Path(cache.path), timed_out)
            self.assertTrue(timed_out.is_dir())

    def test_github_file_links_use_the_raw_host(self):
        link = "https://github.com/example/project/blob/deadbeef/Examples/My%20App.swift?plain=1#L5"
        raw = "https://raw.githubusercontent.com/example/project/deadbeef/Examples/My%20App.swift"
        self.assertEqual(github_raw_url(link), raw)
        self.assertEqual(github_raw_url(raw), raw)

    def test_import_rejects_other_hosts_and_non_source_paths(self):
        for link in (
            "https://github.com.example.org/example/project/blob/main/App.swift",
            "https://github.com@example.org/example/project/blob/main/App.swift",
            "https://github.com/example/project",
            "http://github.com/example/project/blob/main/App.swift",
            "https://github.com/example/project/blob/main/%2e%2e/App.swift",
            "https://github.com/example/project/blob/main/README.md",
        ):
            with self.subTest(link=link), self.assertRaises(PreviewError):
                github_raw_url(link)

    def test_expo_github_import_accepts_only_repository_links(self):
        self.assertEqual(github_repo_url("https://github.com/example/mobile/"), "https://github.com/example/mobile.git")
        for value in (
            "http://github.com/example/mobile",
            "https://github.com.example.org/example/mobile",
            "https://user@github.com/example/mobile",
            "https://github.com/example/mobile/tree/main",
            "https://github.com/example/%2Emobile",
            "https://github.com/example/..",
        ):
            with self.subTest(value=value), self.assertRaises(PreviewError):
                github_repo_url(value)

    def test_expo_github_import_stops_before_install_without_a_lockfile(self):
        def clone_repo(command, cwd, timeout, description, env):
            self.assertEqual(command[0], "git")
            self.assertEqual(command[-2], "https://github.com/example/mobile.git")
            project = Path(command[-1])
            project.mkdir()
            (project / "package.json").write_text("{}")

        with TemporaryDirectory() as directory:
            with patch("scripts.preview_studio.run_project_command", side_effect=clone_repo) as run:
                with self.assertRaisesRegex(PreviewError, "npm lockfile"):
                    stage_github_expo("https://github.com/example/mobile", Path(directory))
                run.assert_called_once()

    def test_existing_app_entry_point_is_preserved(self):
        source = "import SwiftUI\n\n@main\nstruct MyApp: App {}"
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            stage_source(source, folder)
            self.assertEqual((folder / "Source.swift").read_text(), source)
            self.assertFalse((folder / "PreviewApp.swift").exists())

    def test_content_view_gets_an_entry_point_and_import(self):
        source = "struct ContentView: View { var body: some View { Text(\"Hello\") } }"
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            stage_source(source, folder)
            self.assertIn("WindowGroup { ContentView() }", (folder / "PreviewApp.swift").read_text())
            self.assertIn(source, (folder / "Source.swift").read_text())
            self.assertTrue((folder / "Source.swift").read_text().startswith("import SwiftUI\n"))

    def test_public_base_links_keep_the_hosted_directory(self):
        self.assertEqual(https_base("https://example.org/apps"), "https://example.org/apps/")
        for value in ("http://example.org/", "https://example.org/?q=1", "https://user@example.org/"):
            with self.subTest(value=value), self.assertRaises(ArgumentTypeError):
                https_base(value)

    def test_pages_base_preserves_the_site_subpath(self):
        site = {
            "build_type": "legacy",
            "public": True,
            "html_url": "https://example.github.io/project/",
            "source": {"branch": "gh-pages", "path": "/docs"},
        }
        expected = PagesSite("example/project", "gh-pages", "/docs", "https://example.github.io/project/inlay-previews/")
        for repository in ("example/project", "https://github.com/example/project"):
            with patch("scripts.preview_studio.run_project_command", return_value=json.dumps(site)) as run:
                self.assertEqual(github_pages_site(repository), expected)
                self.assertEqual(run.call_args.args[0][-1], "repos/example/project/pages")
        for overrides in ({"build_type": "workflow"}, {"public": False}):
            with patch("scripts.preview_studio.run_project_command", return_value=json.dumps(site | overrides)):
                with self.assertRaisesRegex(PreviewError, "public GitHub Pages site"):
                    github_pages_site("example/project")

    def test_create_pages_site_sets_up_a_public_repository_and_can_retry(self):
        repository = {"full_name": "example/preview-site", "private": False, "default_branch": "site/main"}
        site = {
            "build_type": "legacy",
            "public": True,
            "html_url": "https://example.github.io/preview-site/",
            "source": {"branch": "site/main", "path": "/"},
        }
        calls = []
        files = {}
        pages_attempts = 0

        def github(command, _directory, _timeout, _description, _environment, *, input_text=None):
            nonlocal pages_attempts
            endpoint = command[4]
            data = json.loads(input_text) if input_text else None
            calls.append((endpoint, command[5:], data))
            if endpoint == "user":
                return json.dumps({"login": "example"})
            if endpoint == "user/repos":
                return json.dumps(repository)
            if "/contents/" in endpoint:
                name = endpoint.split("/")[-1]
                if data is None:
                    self.assertTrue(name.endswith("?ref=site%2Fmain"))
                    self.assertIn(name.split("?")[0], files)
                    return json.dumps({"type": "file"})
                if name in files:
                    raise PreviewError("File already exists.")
                files[name] = b64decode(data["content"])
                return "{}"
            self.assertEqual(endpoint, "repos/example/preview-site/pages")
            if data is not None:
                pages_attempts += 1
                if pages_attempts == 1:
                    raise PreviewError("GitHub Pages is temporarily unavailable.")
                return json.dumps(site)
            if pages_attempts == 1:
                raise PreviewError("GitHub Pages is not enabled yet.")
            return json.dumps(site)

        created = {}
        with patch("scripts.preview_studio.run_project_command", side_effect=github):
            with self.assertRaisesRegex(PreviewError, "example/preview-site was created"):
                create_pages_site("preview-site", "example", created)
            result = create_pages_site("preview-site", "example", created)

        self.assertEqual(result, PagesSite(
            "example/preview-site", "site/main", "/", "https://example.github.io/preview-site/inlay-previews/",
        ))
        repo_calls = [(arguments, data) for endpoint, arguments, data in calls if endpoint == "user/repos"]
        self.assertEqual(repo_calls, [(["--method", "POST", "--input", "-"], {
            "name": "preview-site",
            "description": "Interactive previews published with Inlay",
            "private": False,
            "auto_init": True,
        })])
        self.assertEqual(files[".nojekyll"], b"\n")
        self.assertIn(b"Inlay previews", files["index.html"])
        self.assertIn(("repos/example/preview-site/pages", ["--method", "POST", "--input", "-"], {
            "build_type": "legacy",
            "source": {"branch": "site/main", "path": "/"},
        }), calls)

    def test_create_pages_site_does_not_change_an_existing_repo_or_a_different_account(self):
        account = json.dumps({"login": "current"})
        with patch("scripts.preview_studio.run_project_command", return_value=account) as run:
            with self.assertRaisesRegex(PreviewError, "Use 1–100"):
                create_pages_site("../preview", "current", {})
            run.assert_not_called()
            with self.assertRaisesRegex(PreviewError, "The GitHub account changed"):
                create_pages_site("preview", "previous", {})
            run.assert_called_once()
        with patch("scripts.preview_studio.run_project_command", side_effect=[
            account, PreviewError("Repository already exists."),
        ]) as run:
            with self.assertRaisesRegex(PreviewError, "already exists"):
                create_pages_site("preview", "current", {})
            self.assertEqual([call.args[0][4] for call in run.call_args_list], ["user", "user/repos"])

    def test_pages_setup_requires_a_local_request(self):
        handler = partial(
            StudioHandler, executable="inlay", output=Path("/unused"), preview_origin="http://unused/",
            public_base=None, mount_path="/", build_lock=threading.Lock(), pages=None, pages_previews={},
            pages_creation={},
        )
        site = PagesSite("example/preview", "main", "/", "https://example.github.io/preview/inlay-previews/")
        with ThreadingHTTPServer((HOST, 0), handler) as server, ExitStack() as stack:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            stack.callback(server.shutdown)
            stack.enter_context(patch("http.server.BaseHTTPRequestHandler.log_message"))
            create = stack.enter_context(patch("scripts.preview_studio.create_pages_site", return_value=site))
            studio = f"http://{HOST}:{server.server_port}"

            def post(origin):
                return urlopen(Request(studio + "/api/pages/sites", data=b'{"owner":"example","name":"preview"}',
                                       headers={"Content-Type": "application/json", "Origin": origin}), timeout=5)

            with self.assertRaises(HTTPError) as response:
                post("https://example.org")
            self.assertEqual(response.exception.code, 403)
            create.assert_not_called()
            with post(studio) as response:
                self.assertEqual(response.status, 201)
                self.assertEqual(json.load(response), {"repository": "example/preview"})
            create.assert_called_once_with("preview", "example", {})

    def test_studio_publishes_expo_to_selected_sites_and_reuses_a_late_export(self):
        first = PagesSite("example/first", "gh-pages", "/", "https://example.github.io/first/inlay-previews/")
        second = PagesSite("example/second", "site", "/docs", "https://example.github.io/second/inlay-previews/")
        sites = {first.repository: first, second.repository: second}
        state = {}

        def stage(_source, directory):
            project = directory / "app"
            project.mkdir()
            return project

        def export(_source, destination, base_path):
            asset = destination / "_expo/static/web/index.js"
            asset.parent.mkdir(parents=True)
            asset.write_text(base_path)
            (destination / "index.html").write_text(f'<script src="{base_path}/_expo/static/web/index.js"></script>')
            return [{"path": "story/", "label": "/story"}]

        with TemporaryDirectory() as directory, ExitStack() as stack:
            workspace = Path(directory).resolve()
            output = workspace / "exports"
            output.mkdir()

            def serve(handler, **settings):
                server = stack.enter_context(ThreadingHTTPServer((HOST, 0), partial(handler, **settings)))
                threading.Thread(target=server.serve_forever, daemon=True).start()
                stack.callback(server.shutdown)
                return f"http://{HOST}:{server.server_port}"

            preview_origin = serve(PreviewFiles, directory=output, mount_path="/", pages_previews=state)
            studio = serve(
                StudioHandler, executable="inlay", output=output, preview_origin=preview_origin + "/",
                public_base=None, mount_path="/", build_lock=threading.Lock(), pages=None, pages_previews=state,
                pages_creation={}, preview_workspace=workspace,
            )

            def post(path, **data):
                request = Request(studio + path, data=json.dumps(data).encode(), headers={
                    "Content-Type": "application/json",
                    "Origin": studio,
                })
                with urlopen(request, timeout=5) as response:
                    return json.load(response)

            stack.enter_context(patch("http.server.BaseHTTPRequestHandler.log_message"))
            stack.enter_context(patch("scripts.preview_studio.github_pages_site", side_effect=sites.__getitem__))
            stage_project = stack.enter_context(patch("scripts.preview_studio.stage_github_expo", side_effect=stage))
            export_project = stack.enter_context(patch("scripts.preview_studio.publish_expo", side_effect=export))
            published_pages = {"": PublishedPage.from_bytes(b"index"), "story/": PublishedPage.from_bytes(b"story")}
            push = stack.enter_context(patch("scripts.preview_studio.publish_to_pages", return_value=published_pages))
            ready = stack.enter_context(patch("scripts.preview_studio.public_preview_ready", return_value=True))
            with urlopen(studio + "/api/publishing", timeout=5) as response:
                self.assertTrue(json.load(response)["select_repository"])

            project = {"kind": "expo", "source": "https://github.com/example/app"}
            preview_one = post("/api/previews", **project, pagesRepository=first.repository)
            preview_two = post("/api/previews", **project, pagesRepository=second.repository)
            local = post("/api/previews", **project)
            for preview, site in ((preview_one, first), (preview_two, second)):
                identifier = Path(preview["folder"]).name
                base_path = f"{site.mount_path}{identifier}"
                self.assertEqual(preview["pages_repository"], site.repository)
                self.assertEqual(preview["preview_url"], f"{preview_origin}{base_path}/")
                with urlopen(f"{preview_origin}{base_path}/_expo/static/web/index.js", timeout=5) as response:
                    self.assertEqual(response.read().decode(), base_path)
                published = post(preview["publish_url"])
                push.assert_called_with(site, output / identifier, routes=("story/",))
                public_url = f"{site.base_url}{identifier}/"
                self.assertEqual(post(published["status_url"]), {"ready": True, "embed_url": public_url})
                ready.assert_called_with(public_url, published_pages[""])
                ready.return_value = False
                self.assertEqual(post(published["status_url"], route="story/"), {"ready": False})
                ready.assert_called_with(public_url + "story/", published_pages["story/"])
                with self.assertRaises(HTTPError) as response:
                    post(published["status_url"], route="missing/")
                self.assertEqual(response.exception.code, 404)
                ready.return_value = True

            identifier = Path(local["folder"]).name
            draft = state[identifier].expo_draft
            asset = "_expo/static/web/index.js"
            with self.assertRaises(HTTPError) as response:
                post(local["publish_url"])
            self.assertEqual(response.exception.code, 422)
            self.assertEqual(push.call_count, 2)

            push.side_effect = [PreviewError("Git push failed."), published_pages]
            with self.assertRaises(HTTPError) as response:
                post(local["publish_url"], pagesRepository=second.repository)
            self.assertEqual(response.exception.code, 422)
            published_export = push.call_args.args[1]
            self.assertEqual(published_export.name, identifier)
            self.assertEqual((published_export / asset).read_text(), second.mount_path + identifier)

            published = post(local["publish_url"], pagesRepository=second.repository)
            push.assert_called_with(second, published_export, routes=("story/",))
            self.assertEqual(published, post(local["publish_url"], pagesRepository=second.repository))
            self.assertEqual(push.call_count, 4)
            self.assertEqual(published["embed_url"], second.base_url + identifier + "/")
            self.assertEqual(stage_project.call_count, 3)
            self.assertEqual(export_project.call_count, 4)
            self.assertEqual(export_project.call_args.args[0], draft.project)
            self.assertFalse(draft.directory.exists())
            with urlopen(local["preview_url"] + asset, timeout=5) as response:
                self.assertEqual(response.read().decode(), f"/{identifier}")

    def test_public_preview_requires_the_deployed_index(self):
        url = "https://example.github.io/project/inlay-previews/export/"
        index = b"<!doctype html><title>Preview</title>"
        expected = PublishedPage.from_bytes(index)
        for code, response, ready in (
            (22, b"\n404", False),
            (0, index.replace(b"Preview", b"Example") + b"\n200", False),
            (0, index + b"\n302", False),
            (0, index + b"\n200", True),
        ):
            with self.subTest(code=code, response=response):
                result = CompletedProcess([], code, response, b"")
                with patch("scripts.preview_studio.subprocess.run", return_value=result) as run:
                    self.assertEqual(public_preview_ready(url, expected), ready)
                self.assertEqual(run.call_args.args[0][-2:], ["--", url])
                self.assertEqual(run.call_args.kwargs["timeout"], 7)

    def test_public_preview_remains_pending_on_connection_error(self):
        with patch("scripts.preview_studio.subprocess.run", side_effect=TimeoutExpired("curl", 7)):
            self.assertFalse(public_preview_ready("https://example.github.io/preview/index.html", PublishedPage.from_bytes(b"index")))

    def test_pages_publish_refuses_symlinks_in_export(self):
        site = PagesSite("example/project", "gh-pages", "/", "https://example.github.io/project/inlay-previews/")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / ("a" * 32)
            export.mkdir()
            (export / "index.html").write_text("<p>Preview</p>")
            (export / "external.txt").symlink_to(root / "external.txt")
            with patch("scripts.preview_studio.github_pages_site", return_value=site):
                with patch("scripts.preview_studio.pages_git") as git:
                    with self.assertRaisesRegex(PreviewError, "symbolic links"):
                        publish_to_pages(site, export)
                    git.assert_not_called()

    def test_pages_publish_checks_github_file_limit_before_cloning(self):
        site = PagesSite("example/project", "gh-pages", "/", "https://example.github.io/project/inlay-previews/")
        with TemporaryDirectory() as directory:
            export = Path(directory)
            (export / "index.html").write_text("<p>Preview</p>")
            with (export / "App.wasm").open("wb") as asset:
                asset.truncate(GITHUB_MAX_FILE_BYTES + 1)
            with patch("scripts.preview_studio.github_pages_site", return_value=site):
                with patch("scripts.preview_studio.pages_git") as git:
                    with self.assertRaisesRegex(PreviewError, r"App\.wasm exceeds GitHub's 100 MiB file limit"):
                        publish_to_pages(site, export)
                    git.assert_not_called()

    def test_pages_publish_keeps_unrelated_blobs_on_the_remote(self):
        site = PagesSite("example/project", "gh-pages", "/docs", "https://example.github.io/project/inlay-previews/")

        def git(directory, *arguments):
            return check_output(["git", "-C", directory, *arguments], text=True).strip()

        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            seed = root / "seed"
            remote = root / "site.git"
            git(root, "init", "-q", "-b", site.branch, str(seed))
            older = seed / "docs/inlay-previews/older/App.wasm"
            older.parent.mkdir(parents=True)
            older.write_bytes(os.urandom(1024 * 1024))
            (seed / "docs/.nojekyll").write_text("\n")
            (older.parent.parent / "occupied").symlink_to("../example")
            git(seed, "add", "--all")
            git(seed, "-c", "user.name=Inlay fixture", "-c", "user.email=fixture@example.test", "commit", "-m", "Site")
            previous_blob = git(seed, "rev-parse", "HEAD:docs/inlay-previews/older/App.wasm")
            git(root, "clone", "-q", "--bare", str(seed), str(remote))
            git(remote, "config", "uploadpack.allowFilter", "true")
            git(remote, "config", "uploadpack.allowAnySHA1InWant", "true")

            def checked_git(checkout, *arguments):
                result = pages_git(checkout, *arguments)
                if arguments[0] == "push":
                    objects = git(checkout, "rev-list", "--objects", "--all", "--missing=print").splitlines()
                    self.assertIn(f"?{previous_blob}", objects)
                    self.assertFalse((checkout / "docs/inlay-previews/older").exists())
                return result

            preview = root / ("a" * 32)
            preview.mkdir()
            index = preview / "index.html"
            index.write_bytes(b"New preview")
            story_index = preview / "story/한글/index.html"
            story_index.parent.mkdir(parents=True)
            story_index.write_bytes(b"New story")
            routes = ("story/%ED%95%9C%EA%B8%80/",)
            expected_pages = {"": PublishedPage.from_bytes(b"New preview"), routes[0]: PublishedPage.from_bytes(b"New story")}
            occupied = root / "occupied"
            occupied.mkdir()
            (occupied / "index.html").write_bytes(b"Another preview")
            settings = {
                "GIT_ALLOW_PROTOCOL": "file",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"url.{remote.as_uri()}.insteadOf",
                "GIT_CONFIG_VALUE_0": f"https://github.com/{site.repository}.git",
                "GIT_AUTHOR_NAME": "Inlay fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.test",
                "GIT_COMMITTER_NAME": "Inlay fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.test",
            }
            with patch.dict(os.environ, settings), patch("scripts.preview_studio.github_pages_site", return_value=site), \
                    patch("scripts.preview_studio.pages_git", side_effect=checked_git):
                self.assertEqual(publish_to_pages(site, preview, routes=routes), expected_pages)
                commit = git(remote, "rev-parse", site.branch)
                index.write_bytes(b"Different local preview")
                story_index.write_bytes(b"Different local story")
                self.assertEqual(publish_to_pages(site, preview, routes=routes), expected_pages)
                with self.assertRaisesRegex(PreviewError, "preview folder cannot be a symbolic link"):
                    publish_to_pages(site, occupied)
                self.assertEqual(git(remote, "rev-parse", site.branch), commit)

            self.assertEqual(git(remote, "rev-parse", f"{site.branch}:docs/inlay-previews/older/App.wasm"), previous_blob)
            self.assertEqual(git(remote, "show", f"{site.branch}:docs/inlay-previews/{preview.name}/index.html"), "New preview")

    def test_preview_asset_transfer_handles_client_disconnects(self):
        handler = object.__new__(PreviewFiles)
        for error in (BrokenPipeError(), ConnectionResetError()):
            with self.subTest(error=error), patch(
                "http.server.SimpleHTTPRequestHandler.copyfile", side_effect=error,
            ):
                handler.close_connection = False
                handler.copyfile(None, None)
                self.assertTrue(handler.close_connection)

        with patch("http.server.SimpleHTTPRequestHandler.copyfile", side_effect=OSError("Read failed")):
            with self.assertRaisesRegex(OSError, "Read failed"):
                handler.copyfile(None, None)

    def test_expo_pages_have_portable_urls_for_only_prerendered_app_routes(self):
        base = "/docs/previews/sample"
        html = f"<script defer src='{base}/_expo/static/js/web/entry.js'></script>"
        with TemporaryDirectory() as directory:
            export = Path(directory) / "export"
            export.mkdir()
            for filename, document in {
                "index.html": html,
                "explore.html": html,
                "story/서울 산책.html": html,
                "settings/index.html": html,
                "help.html": "<p>Site help</p>",
                "_sitemap.html": html,
                "+not-found.html": html,
                "story/[slug].html": html,
                "conflict.html": html,
                "conflict/index.html": "<p>Custom folder</p>",
                "blocked.html": html,
            }.items():
                file = export / filename
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(document, encoding="utf-8")
            external = Path(directory) / "external"
            external.mkdir()
            (export / "blocked").symlink_to(external, target_is_directory=True)

            pages = prepare_expo_pages(export, base)

            self.assertEqual(pages, [
                {"path": "explore/", "label": "/explore"},
                {"path": "settings/", "label": "/settings"},
                {"path": "story/%EC%84%9C%EC%9A%B8%20%EC%82%B0%EC%B1%85/", "label": "/story/서울 산책"},
            ])
            self.assertEqual((export / "explore/index.html").read_text(encoding="utf-8"), html)
            self.assertEqual((export / "story/서울 산책/index.html").read_text(encoding="utf-8"), html)
            self.assertEqual((export / "conflict/index.html").read_text(encoding="utf-8"), "<p>Custom folder</p>")
            self.assertEqual((export / "explore.html").read_text(encoding="utf-8"), html)
            self.assertFalse((external / "index.html").exists())

    def test_expo_page_preparation_does_not_write_through_an_export_symlink(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            external = root / "external"
            external.mkdir()
            (external / "index.html").write_text("<title>Existing directory</title>")
            (external / "explore.html").write_text(
                '<script src="/preview/_expo/static/js/web/entry.js"></script>'
            )

            def fake_export(project, arguments, timeout):
                Path(arguments[-1]).symlink_to(external, target_is_directory=True)

            with patch("scripts.preview_studio.configure_expo"):
                with patch("scripts.preview_studio.run_expo", side_effect=fake_export):
                    with self.assertRaisesRegex(PreviewError, "static web export"):
                        publish_expo(root / "app", root / "preview", "/preview")

            self.assertFalse((external / "explore").exists())
            self.assertFalse((root / "preview").exists())

    def test_expo_project_reports_missing_dependencies(self):
        with TemporaryDirectory() as directory:
            project = Path(directory) / "My app"
            project.mkdir()
            (project / "package.json").write_text("{}")
            with self.assertRaisesRegex(PreviewError, "dependencies"):
                expo_project(str(project))

    def test_expo_export_applies_static_host_settings_to_a_copy(self):
        with TemporaryDirectory() as directory:
            project = Path(directory).resolve() / "My app"
            project.mkdir()
            (project / EXPO_CLI).parent.mkdir(parents=True)
            (project / EXPO_CLI).touch()
            (project / "package.json").write_text("{}")
            original_config = project / "app.config.js"
            original_config.write_text("module.exports = { name: 'My app' };")
            output = project / "previews"
            output.mkdir()
            destination = output / ("a" * 32)
            base_path = f"/apps/{destination.name}"

            def fake_expo(staged_project, arguments, timeout):
                self.assertNotEqual(staged_project, project)
                self.assertFalse((staged_project / output.name).exists())
                if arguments[0] == "config":
                    self.assertTrue((staged_project / original_config.name).is_file())
                    return '{"name":"My app","web":{"output":"server"},"experiments":{"typedRoutes":true}}'

                config = json.loads((staged_project / "app.config.json").read_text())["expo"]
                self.assertFalse((staged_project / original_config.name).exists())
                self.assertEqual(config["web"], {"output": "static", "bundler": "metro"})
                self.assertEqual(config["experiments"], {"typedRoutes": True, "baseUrl": base_path})
                staged_export = Path(arguments[-1])
                staged_export.mkdir()
                (staged_export / "index.html").write_text("<p>My app</p>")

            with patch("scripts.preview_studio.run_expo", side_effect=fake_expo):
                export_expo(str(project), destination, base_path)

            self.assertEqual(original_config.read_text(), "module.exports = { name: 'My app' };")
            self.assertFalse((project / "app.config.json").exists())
            self.assertEqual((destination / "index.html").read_text(), "<p>My app</p>")
            self.assertEqual(list(output.iterdir()), [destination])


if __name__ == "__main__":
    unittest.main()

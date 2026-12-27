use super::{
    BrowserModule, Result, Sources, build_guest, checked, copy_tree, sources, swift_command,
};
use std::ffi::OsStr;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

const RUNTIME_DIRECTORY: &str = "prebuilt/SwiftRuntime";
const VERSION_FILE: &str = "compiler-version";
const RUNTIME_ARCHIVE: &str = "Runtime.a";
const KINGFISHER_SUPPORT: &str = "PilotClawStaticKingfisher";
const KINGFISHER_ARCHIVE: &str = "Kingfisher.a";

const BOOTSTRAP_SOURCE: &str = r#"
import SwiftUI

@main
struct RuntimeBootstrap: App {
    var body: some Scene {
        WindowGroup { Text("Inlay") }
    }
}
"#;

pub(super) struct SwiftRuntime {
    directory: PathBuf,
}

impl SwiftRuntime {
    pub(super) fn open(workspace: &Path, sources: &Sources) -> Result<Option<Self>> {
        let directory = workspace.join(RUNTIME_DIRECTORY);
        if !directory.join(VERSION_FILE).is_file() {
            return Ok(None);
        }
        // A project module with the same name must be resolved by the source build.
        let has_module = |name: &str| directory.join(format!("{name}.swiftmodule")).exists();
        if std::iter::once(&sources.app)
            .chain(&sources.libraries)
            .any(|module| has_module(&module.name))
        {
            return Ok(None);
        }
        #[cfg(target_os = "macos")]
        if sources
            .c_libraries
            .iter()
            .any(|module| has_module(&module.name))
        {
            return Ok(None);
        }
        let version = fs::read_to_string(directory.join(VERSION_FILE))?;
        if version != compiler_version()? {
            return Ok(None);
        }
        Ok(Some(Self { directory }))
    }

    pub(super) fn add_flags(&self, command: &mut Command, workspace: &Path, kingfisher: bool) {
        let module_map = workspace.join("ios/Sources/PilotClawLayoutABI/module.modulemap");
        let mut module_map_flag = std::ffi::OsString::from("-fmodule-map-file=");
        module_map_flag.push(module_map);
        command
            .args(["-Xswiftc", "-I", "-Xswiftc"])
            .arg(&self.directory)
            .arg("-Xcc")
            .arg(module_map_flag)
            .args(["-Xlinker", "--whole-archive", "-Xlinker"])
            .arg(self.directory.join(RUNTIME_ARCHIVE));
        if kingfisher {
            command
                .arg("-Xlinker")
                .arg(self.directory.join(KINGFISHER_ARCHIVE));
        }
        command.args(["-Xlinker", "--no-whole-archive"]);
    }
}

pub(super) fn package(workspace: &Path, scratch: &Path) -> Result<()> {
    let bootstrap = scratch.join("RuntimeBootstrap.swift");
    fs::write(&bootstrap, BOOTSTRAP_SOURCE)?;
    let input = sources(&bootstrap, None, None, scratch, Default::default())?;
    build_guest(
        workspace,
        scratch,
        &input,
        true,
        Some(&workspace.join(RUNTIME_DIRECTORY)),
    )?;
    Ok(())
}

pub(super) fn save(
    package: &Path,
    products: &Path,
    destination: &Path,
    app_module: &str,
) -> Result<()> {
    fs::create_dir(destination)?;
    let kingfisher_facade = BrowserModule::Kingfisher.name();
    let mut objects = Vec::new();
    let mut kingfisher_objects = Vec::new();
    for entry in fs::read_dir(products)? {
        let entry = entry?;
        let path = entry.path();
        let name = path.file_stem().and_then(OsStr::to_str);
        if name == Some(app_module) || name == Some(kingfisher_facade) {
            continue;
        }
        match path.extension().and_then(OsStr::to_str) {
            Some("swiftmodule") if entry.file_type()?.is_dir() => {
                copy_tree(&path, &destination.join(entry.file_name()))?;
            }
            Some("objlib") => {
                let archive = if name == Some(KINGFISHER_SUPPORT) {
                    &mut kingfisher_objects
                } else {
                    &mut objects
                };
                for object in fs::read_dir(path)? {
                    let object = object?.path();
                    if object.extension() == Some(OsStr::new("o")) {
                        archive.push(object);
                    }
                }
            }
            _ => {}
        }
    }
    for module in ["SwiftUI", "UIKit", "Dispatch", KINGFISHER_SUPPORT] {
        if !destination.join(format!("{module}.swiftmodule")).is_dir() {
            return Err(
                format!("Swift did not emit the {module} module for the release runtime.").into(),
            );
        }
    }
    archive(&destination.join(RUNTIME_ARCHIVE), &mut objects)?;
    archive(
        &destination.join(KINGFISHER_ARCHIVE),
        &mut kingfisher_objects,
    )?;
    fs::copy(
        package.join(".build/checkouts/OpenCombine/LICENSE"),
        destination.join("OpenCombine-LICENSE.txt"),
    )?;
    fs::write(destination.join(VERSION_FILE), compiler_version()?)?;
    Ok(())
}

fn archive(path: &Path, objects: &mut [PathBuf]) -> Result<()> {
    if objects.is_empty() {
        return Err(format!("Swift did not emit objects for {}.", path.display()).into());
    }
    objects.sort();
    // Object basenames such as exports.o can occur in multiple Swift modules.
    checked(
        swift_command("llvm-ar")
            .arg("qcs")
            .arg(path)
            .args(objects)
            .output()?,
        "Archiving the precompiled Swift runtime",
    )?;
    // The final guest link strips debug info. Keep it out of the shipped archive too.
    match swift_command("llvm-objcopy")
        .arg("--strip-debug")
        .arg(path)
        .output()
    {
        Ok(output) => checked(
            output,
            "Removing debug info from the precompiled Swift archive",
        )?,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.into()),
    };
    Ok(())
}

fn compiler_version() -> Result<String> {
    let version = checked(
        swift_command("swift").arg("--version").output()?,
        "Identifying Swift",
    )?;
    Ok(version.lines().next().unwrap_or_default().to_owned())
}

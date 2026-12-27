use std::collections::BTreeSet;
use std::fs::{self, File, FileType, OpenOptions};
use std::io;
use std::path::{Path, PathBuf};

pub(super) struct StudioBuildCache {
    pub(super) package: PathBuf,
    _lock: File,
}

impl StudioBuildCache {
    pub(super) fn open() -> io::Result<Option<Self>> {
        let Some(directory) =
            std::env::var_os("INLAY_STUDIO_SWIFT_BUILD").filter(|path| !path.is_empty())
        else {
            return Ok(None);
        };
        let directory = Path::new(&directory).canonicalize()?;
        let lock = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(false)
            .open(directory.join("build.lock"))?;
        lock.lock()?;
        let package = directory.join("package");
        fs::create_dir_all(&package)?;
        Ok(Some(Self {
            package,
            _lock: lock,
        }))
    }

    pub(super) fn update(&self, staged: &Path) -> io::Result<()> {
        for entry in ["App", "Modules", "Package.swift"] {
            sync_input(&staged.join(entry), &self.package.join(entry))?;
        }
        let archive = self.package.join("libpilotclaw_engine.a");
        let contents = fs::read(staged.join("libpilotclaw_engine.a"))?;
        match fs::read(&archive) {
            Ok(existing) if existing == contents => return Ok(()),
            Ok(_) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
        // The Rust archive is passed as a linker flag outside SwiftPM's target graph.
        match fs::remove_dir_all(self.package.join(".build")) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
        fs::write(archive, contents)
    }
}

fn input_type(path: &Path) -> io::Result<Option<FileType>> {
    match fs::symlink_metadata(path) {
        Ok(metadata) => Ok(Some(metadata.file_type())),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error),
    }
}

fn remove_input(path: &Path, kind: FileType) -> io::Result<()> {
    if kind.is_dir() {
        fs::remove_dir_all(path)
    } else {
        fs::remove_file(path)
    }
}

fn sync_input(staged: &Path, cached: &Path) -> io::Result<()> {
    let source = input_type(staged)?;
    let existing = input_type(cached)?;
    if let Some(kind) = existing
        && source != Some(kind)
    {
        remove_input(cached, kind)?;
    }
    let Some(kind) = source else {
        return Ok(());
    };
    if !kind.is_dir() {
        let contents = fs::read(staged)?;
        // SwiftPM uses the modification time when deciding which inputs to rebuild.
        if existing != source || fs::read(cached)? != contents {
            fs::write(cached, contents)?;
        }
        return Ok(());
    }
    fs::create_dir_all(cached)?;
    let names = fs::read_dir(staged)?
        .map(|entry| entry.map(|entry| entry.file_name()))
        .collect::<io::Result<BTreeSet<_>>>()?;
    for entry in fs::read_dir(cached)? {
        let entry = entry?;
        if !names.contains(&entry.file_name()) {
            remove_input(&entry.path(), entry.file_type()?)?;
        }
    }
    for name in names {
        sync_input(&staged.join(&name), &cached.join(name))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cli::Scratch;
    use std::fs::FileTimes;
    use std::time::{Duration, UNIX_EPOCH};

    #[test]
    fn reuses_unchanged_inputs_and_removes_deleted_sources() {
        let scratch = Scratch::new().unwrap();
        let staged = scratch.0.join("stage");
        let cached = scratch.0.join("cache");
        fs::create_dir(&staged).unwrap();
        fs::write(staged.join("Example.swift"), "original").unwrap();
        fs::write(staged.join("Other.swift"), "delete me").unwrap();
        sync_input(&staged, &cached).unwrap();
        let previous = UNIX_EPOCH + Duration::from_secs(60);
        File::options()
            .write(true)
            .open(cached.join("Example.swift"))
            .unwrap()
            .set_times(FileTimes::new().set_modified(previous))
            .unwrap();

        sync_input(&staged, &cached).unwrap();
        assert_eq!(
            fs::metadata(cached.join("Example.swift"))
                .unwrap()
                .modified()
                .unwrap(),
            previous
        );

        fs::write(staged.join("Example.swift"), "edited").unwrap();
        fs::remove_file(staged.join("Other.swift")).unwrap();
        sync_input(&staged, &cached).unwrap();
        assert_eq!(
            fs::read_to_string(cached.join("Example.swift")).unwrap(),
            "edited"
        );
        assert!(!cached.join("Other.swift").exists());
    }

    #[test]
    fn invalidates_swift_outputs_when_the_rust_archive_changes() {
        let scratch = Scratch::new().unwrap();
        let staged = scratch.0.join("stage");
        let package = scratch.0.join("package");
        fs::create_dir(&staged).unwrap();
        fs::create_dir_all(package.join(".build")).unwrap();
        fs::write(staged.join("libpilotclaw_engine.a"), "original").unwrap();
        fs::write(package.join("libpilotclaw_engine.a"), "original").unwrap();
        let cache = StudioBuildCache {
            package,
            _lock: File::create(scratch.0.join("lock")).unwrap(),
        };

        cache.update(&staged).unwrap();
        assert!(cache.package.join(".build").is_dir());
        fs::write(staged.join("libpilotclaw_engine.a"), "changed").unwrap();
        cache.update(&staged).unwrap();
        assert!(!cache.package.join(".build").exists());
        assert_eq!(
            fs::read(cache.package.join("libpilotclaw_engine.a")).unwrap(),
            b"changed"
        );
    }
}

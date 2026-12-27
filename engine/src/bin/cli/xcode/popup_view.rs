use super::Result;
use std::ffi::OsStr;
use std::fs;
use std::path::{Path, PathBuf};

pub(super) const MODULE: &str = "PopupView";
pub(super) const INTROSPECT: &str = "SwiftUIIntrospect";

pub(super) fn source_override(root: &Path, paths: &[PathBuf]) -> Result<Option<(PathBuf, String)>> {
    let Some(view) = paths
        .iter()
        .find(|path| path.file_name() == Some(OsStr::new("PopupView.swift")))
    else {
        return Ok(None);
    };
    let utils = view.with_file_name("Utils.swift");
    if !paths.contains(&utils) {
        return Ok(None);
    }
    let content = fs::read_to_string(root.join(view))?;
    if !has_native_introspection(&content) {
        return Ok(None);
    }
    for path in paths.iter().filter(|path| *path != view) {
        if fs::read_to_string(root.join(path))?.contains("import SwiftUIIntrospect") {
            return Ok(None);
        }
    }
    let utils_content = fs::read_to_string(root.join(&utils))?;
    Ok(include_browser_viewport(&utils_content).map(|source| (utils, source)))
}

fn has_native_introspection(content: &str) -> bool {
    content.matches("import SwiftUIIntrospect").count() == 1
        && content.contains("#if os(iOS)\n@_spi(Advanced) import SwiftUIIntrospect\n#endif")
}

fn include_browser_viewport(content: &str) -> Option<String> {
    let imports = "import Foundation\n\n";
    let viewport = "static var screenSize: CGSize {\n#if os(iOS) || os(tvOS)\n        return UIScreen.main.bounds.size";
    if !content.contains(imports) || !content.contains(viewport) {
        return None;
    }
    Some(
        content
            .replacen(imports, "import Foundation\nimport UIKit\n", 1)
            .replacen(
                viewport,
                &viewport.replace("os(tvOS)", "os(tvOS) || os(WASI)"),
                1,
            ),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_drops_the_native_only_introspection_dependency() {
        assert!(has_native_introspection(
            "#if os(iOS)\n@_spi(Advanced) import SwiftUIIntrospect\n#endif\n"
        ));
        assert!(!has_native_introspection("import SwiftUIIntrospect\n"));
        assert!(!has_native_introspection(
            "#if os(iOS) || os(WASI)\n@_spi(Advanced) import SwiftUIIntrospect\n#endif\n"
        ));
    }

    #[test]
    fn uses_the_same_viewport_for_wasi_without_shifting_source_lines() {
        let original = "import Foundation\n\nextension CGSize {\n    static var screenSize: CGSize {\n#if os(iOS) || os(tvOS)\n        return UIScreen.main.bounds.size\n#endif\n    }\n}\n";
        let patched = include_browser_viewport(original).unwrap();
        assert_eq!(patched.lines().count(), original.lines().count());
        assert!(patched.contains("import UIKit\n"));
        assert!(patched.contains("os(tvOS) || os(WASI)"));
        assert!(include_browser_viewport(&patched).is_none());
    }
}

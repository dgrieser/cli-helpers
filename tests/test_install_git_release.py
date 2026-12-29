from pathlib import Path
import subprocess
import unittest

INSTALL_GIT_RELEASE = Path(__file__).resolve().parents[1] / "install-git-release"

SCRIPT = r"""
EXCLUDES=()
eval "$(sed -n -e '/^function matches_exclude() {$/,/^}$/p' \
    -e '/^function filter_excluded_artifacts() {$/,/^}$/p' \
    -e '/^function matching_binary_files() {$/,/^}$/p' "${INSTALL_GIT_RELEASE}")"
"$@"
"""


class ArchiveFilesTest(unittest.TestCase):
    """Runs the functions that pick the binary from the files of an archive."""

    def run_function(self, *args):
        result = subprocess.run(
            ["bash", "-c", SCRIPT, "bash", *args],
            env={"PATH": "/usr/bin:/bin", "INSTALL_GIT_RELEASE": str(INSTALL_GIT_RELEASE)},
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout.splitlines()

    def test_translated_readmes_are_no_binaries(self):
        files = ["CHANGELOG.md", "LICENSE", "README", "README-zh_CN.md", "README.md",
                 "README.zh-TW.md", "README_de.md", "helmfile"]
        self.assertEqual(self.run_function("filter_excluded_artifacts", "\n".join(files)), ["helmfile"])

    def test_names_that_only_start_like_a_readme_are_kept(self):
        files = ["readme-cli", "README-tool"]
        self.assertEqual(self.run_function("filter_excluded_artifacts", "\n".join(files)), files)

    def test_folder_with_the_name_of_the_binary_does_not_match(self):
        files = ["himalaya", "share/", "share/doc/himalaya/", "share/doc/himalaya/config.sample.toml"]
        self.assertEqual(self.run_function("matching_binary_files", "\n".join(files), "himalaya"), ["himalaya"])

    def test_binary_in_a_folder_of_its_name_matches(self):
        files = ["tool/", "tool/README.md", "tool/tool"]
        self.assertEqual(self.run_function("matching_binary_files", "\n".join(files), "tool"), ["tool/tool"])


if __name__ == "__main__":
    unittest.main()

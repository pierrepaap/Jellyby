"""Hardware-free tests for the source-only Jellyby app package track."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
PACKAGER = REPO / "scripts" / "package-app.sh"
INSTALLER = REPO / "scripts" / "install-app-package.sh"
WORKFLOW = REPO / ".github" / "workflows" / "build-app-package.yml"
DEVELOPMENT_DOC = REPO / "docs" / "development.md"


def run(*args, **kwargs):
    return subprocess.run(args, text=True, capture_output=True, **kwargs)


@unittest.skipUnless(shutil.which("git"), "git is required")
class AppPackageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        (self.source / "scripts").mkdir(parents=True)
        shutil.copy2(PACKAGER, self.source / "scripts" / PACKAGER.name)
        shutil.copy2(INSTALLER, self.source / "scripts" / INSTALLER.name)
        shutil.copy2(REPO / "mpv-package.conf", self.source / "mpv-package.conf")
        (self.source / "tracked.txt").write_text("committed source\n", encoding="utf-8")
        (self.source / "setup.sh").write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"${JELLYBY_VERSION:-unset}\" >> \"$SETUP_MARKER\"\n",
            encoding="utf-8",
        )
        (self.source / "setup.sh").chmod(0o755)
        self.git("init", "-q")
        self.git("config", "user.email", "tests@example.invalid")
        self.git("config", "user.name", "App package tests")
        self.git("add", ".")
        self.git("commit", "-qm", "test source")
        self.commit = self.git("rev-parse", "HEAD").stdout.strip()

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        result = run("git", "-C", str(self.source), *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def package(self, version="1.2.3", out_name="out"):
        out = self.root / out_name
        result = run("bash", str(self.source / "scripts" / PACKAGER.name),
                     version, str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        return out, result

    def test_workflow_checks_out_release_tag_and_documents_default_branch(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        checkout_ref = "ref: ${{ github.event.release.tag_name || github.ref }}"
        self.assertIn(checkout_ref, workflow)
        self.assertIn(
            "group: build-app-package-${{ github.event.release.tag_name || github.ref }}",
            workflow,
        )
        self.assertIn("cancel-in-progress: false", workflow)
        development = DEVELOPMENT_DOC.read_text(encoding="utf-8")
        self.assertIn("default branch (`main`)", development)
        self.assertIn("will **not** run it automatically",
                      " ".join(development.split()))

    def test_manifest_checksum_archive_and_reproducibility(self):
        out, result = self.package()
        self.assertIn(self.commit, result.stdout)
        archive = out / "jellyby-app-1.2.3.tar.gz"
        manifest_path = out / "jellyby-app-1.2.3.manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(manifest["version"], "1.2.3")
        self.assertEqual(manifest["source_commit"], self.commit)
        self.assertEqual(manifest["archive_sha256"], digest)
        self.assertFalse(manifest["custom_mpv"]["included"])
        self.assertEqual(manifest["custom_mpv"]["package"], "jellyby-mpv")
        checksum = (out / "jellyby-app-1.2.3.tar.gz.sha256").read_text(encoding="utf-8")
        self.assertEqual(checksum.split(), [digest, archive.name])
        with tarfile.open(archive, "r:gz") as tf:
            names = tf.getnames()
            for member in tf.getmembers():
                self.assertFalse(member.name.startswith("/"))
                self.assertNotIn("..", member.name.split("/"))
                self.assertTrue(member.isfile() or member.isdir())
        self.assertIn("tracked.txt", names)
        self.assertIn("scripts/install-app-package.sh", names)
        self.assertFalse(any("/.git/" in "/" + n or "__pycache__" in n for n in names))
        self.assertTrue((out / "jellyby-app-1.2.3-install.sh").is_file())

        second, _ = self.package(out_name="second")
        self.assertEqual(archive.read_bytes(),
                         (second / archive.name).read_bytes())
        self.assertEqual(manifest_path.read_bytes(),
                         (second / manifest_path.name).read_bytes())

    def test_dirty_checkout_and_unsafe_version_are_refused(self):
        (self.source / "tracked.txt").write_text("uncommitted\n", encoding="utf-8")
        result = run("bash", str(self.source / "scripts" / PACKAGER.name),
                     "1.2.3", str(self.root / "out"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dirty checkout", result.stderr)
        self.git("checkout", "--", "tracked.txt")
        result = run("bash", str(self.source / "scripts" / PACKAGER.name),
                     "../bad", str(self.root / "out"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid version", result.stderr)

    def install(self, bundle, install_root, *extra, env=None):
        environment = os.environ.copy()
        environment["JELLYBY_INSTALL_ROOT"] = str(install_root)
        environment["SETUP_MARKER"] = str(self.root / "setup-ran")
        # Host automation must not accidentally enable provisioning in tests.
        environment.pop("JELLYBY_SETUP", None)
        if env:
            environment.update(env)
        return run("bash", str(bundle / "jellyby-app-1.2.3-install.sh"),
                   str(bundle / "jellyby-app-1.2.3.tar.gz"), *extra, env=environment)

    def test_installer_verifies_and_does_not_run_setup_by_default(self):
        bundle, _ = self.package()
        install_root = self.root / "installed"
        result = self.install(bundle, install_root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Verified SHA256, manifest and archive paths", result.stdout)
        self.assertIn("No system packages", result.stdout)
        self.assertFalse((self.root / "setup-ran").exists())
        dest = install_root / "1.2.3"
        self.assertEqual((dest / "tracked.txt").read_text(encoding="utf-8"),
                         "committed source\n")
        self.assertEqual((dest / ".jellyby-app-version").read_text(encoding="utf-8"),
                         "1.2.3\n")
        self.assertEqual((install_root / "current-version").read_text(encoding="utf-8"),
                         "1.2.3\n")

    def test_installer_dry_run_verifies_without_extracting(self):
        bundle, _ = self.package()
        install_root = self.root / "installed"
        result = self.install(bundle, install_root, "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Dry run only", result.stdout)
        self.assertFalse(install_root.exists())
        self.assertFalse((self.root / "setup-ran").exists())

    def test_installer_runs_setup_only_when_explicit(self):
        bundle, _ = self.package()
        ignored_env = self.install(bundle, self.root / "env-install",
                                   env={"JELLYBY_SETUP": "1"})
        self.assertEqual(ignored_env.returncode, 0, ignored_env.stderr)
        self.assertFalse((self.root / "setup-ran").exists())
        result = self.install(bundle, self.root / "installed", "--setup")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "setup-ran").read_text(encoding="utf-8"),
                         "1.2.3\n")

    def test_installer_rejects_tampering_and_bad_detached_checksum(self):
        for mode in ("archive", "checksum"):
            with self.subTest(mode=mode):
                bundle, _ = self.package(out_name="out-" + mode)
                archive = bundle / "jellyby-app-1.2.3.tar.gz"
                if mode == "archive":
                    with archive.open("ab") as f:
                        f.write(b"tampered")
                else:
                    (bundle / (archive.name + ".sha256")).write_text(
                        "0" * 64 + "  " + archive.name + "\n", encoding="utf-8")
                result = self.install(bundle, self.root / ("installed-" + mode))
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / ("installed-" + mode) / "1.2.3").exists())

    def test_installer_rejects_unsafe_archive_paths(self):
        for bad_name in ("../escape", "/absolute"):
            with self.subTest(path=bad_name):
                bundle = self.root / ("unsafe-" + bad_name.replace("/", "_"))
                bundle.mkdir()
                archive = bundle / "jellyby-app-1.2.3.tar.gz"
                with tarfile.open(archive, "w:gz") as tf:
                    data = b"bad\n"
                    info = tarfile.TarInfo(bad_name)
                    info.size = len(data)
                    import io
                    tf.addfile(info, io.BytesIO(data))
                digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                manifest = {
                    "format": 1, "package": "jellyby-app", "version": "1.2.3",
                    "source_commit": self.commit, "archive": archive.name,
                    "archive_sha256": digest,
                }
                (bundle / "jellyby-app-1.2.3.manifest.json").write_text(
                    json.dumps(manifest), encoding="utf-8")
                shutil.copy2(INSTALLER, bundle / "jellyby-app-1.2.3-install.sh")
                result = self.install(bundle, self.root / "safe-install")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Unsafe archive member", result.stderr)
                self.assertFalse((self.root / "escape").exists())


if __name__ == "__main__":
    unittest.main()

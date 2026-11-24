#!/usr/bin/env python3
"""Tests for building vip firmware and namchain binaries on piv and offline staging."""

import os
import pathlib
import stat
import subprocess
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]
SETUP_TOOLCHAIN = REPO / "firmware" / "setup-toolchain.sh"
BUILD_SH = REPO / "firmware" / "build.sh"
DEPLOY_FIRMWARE = REPO / "scripts" / "deploy-firmware"
DEPLOY_ENGINE = REPO / "scripts" / "deploy-engine"


def make_executable(path, content):
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class PivDeployScripts(unittest.TestCase):
    def test_shell_syntax_is_valid(self):
        checks = [
            ("bash", SETUP_TOOLCHAIN),
            ("sh", BUILD_SH),
            ("bash", DEPLOY_FIRMWARE),
            ("bash", DEPLOY_ENGINE),
        ]
        for shell, script in checks:
            done = subprocess.run([shell, "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(done.returncode, 0, f"{script.name}: {done.stderr}")

    def test_help_and_invalid_options(self):
        for script in (DEPLOY_FIRMWARE, DEPLOY_ENGINE):
            help_res = subprocess.run([str(script), "--help"], capture_output=True, text=True, check=False)
            self.assertEqual(help_res.returncode, 0, f"{script.name} --help: {help_res.stderr}")
            self.assertIn("--build-only", help_res.stdout)

            bad_res = subprocess.run([str(script), "--definitely-invalid"], capture_output=True, text=True, check=False)
            self.assertEqual(bad_res.returncode, 2, f"{script.name} invalid flag returned {bad_res.returncode}")

        conflict_fw = subprocess.run(
            [str(DEPLOY_FIRMWARE), "--build-only", "--flash-staged", "latest"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(conflict_fw.returncode, 2)

        conflict_eng = subprocess.run(
            [str(DEPLOY_ENGINE), "--host", "vip", "--build-only", "--install-staged", "latest"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(conflict_eng.returncode, 2)

        missing_val = subprocess.run([str(DEPLOY_FIRMWARE), "--commit"], capture_output=True, text=True, check=False)
        self.assertEqual(missing_val.returncode, 2)

    def test_build_sh_fails_cleanly_without_toolchain(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "PATH": "/usr/bin:/bin",
                "HOME": tmp,
                "PICO_ROOT": tmp,
            }
            done = subprocess.run([str(BUILD_SH)], capture_output=True, text=True, env=env, check=False)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("setup-toolchain.sh", done.stderr)

    def _mock_bin_env(self, tmp_dir):
        bin_dir = pathlib.Path(tmp_dir) / "bin"
        bin_dir.mkdir()
        ssh_log = pathlib.Path(tmp_dir) / "ssh.log"
        lock_log = pathlib.Path(tmp_dir) / "host-lock.log"
        docker_log = pathlib.Path(tmp_dir) / "docker.log"

        make_executable(
            bin_dir / "ssh",
            f"""#!/usr/bin/env python3
import sys
with open({str(ssh_log)!r}, "a", encoding="utf-8") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
sys.stdin.buffer.read()
""",
        )
        make_executable(
            bin_dir / "host-lock",
            f"""#!/usr/bin/env python3
import sys
with open({str(lock_log)!r}, "a", encoding="utf-8") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
sys.exit(99)
""",
        )
        make_executable(
            bin_dir / "docker",
            f"""#!/usr/bin/env python3
import sys
with open({str(docker_log)!r}, "a", encoding="utf-8") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
sys.exit(98)
""",
        )
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        return env, ssh_log, lock_log, docker_log

    def test_deploy_firmware_build_only_targets_piv_and_skips_vip_and_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, ssh_log, lock_log, _ = self._mock_bin_env(tmp)
            done = subprocess.run(
                [str(DEPLOY_FIRMWARE), "--host", "vip", "--builder", "piv", "--commit", "HEAD", "--build-only"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("--flash-staged", done.stdout)
            calls = ssh_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls), 1)
            self.assertIn(" piv ", f" {calls[0]} ")
            self.assertNotIn(" vip ", f" {calls[0]} ")
            self.assertFalse(lock_log.exists(), "host-lock must not run during --build-only")

    def test_deploy_engine_build_only_targets_piv_and_skips_vip_lock_and_docker(self):
        namchain = REPO.parent / "namchain"
        if not (namchain / ".git").exists():
            self.skipTest("namchain sibling checkout not present")
        with tempfile.TemporaryDirectory() as tmp:
            env, ssh_log, lock_log, docker_log = self._mock_bin_env(tmp)
            done = subprocess.run(
                [str(DEPLOY_ENGINE), "--host", "vip", "--builder", "piv", "--commit", "HEAD", "--build-only"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("--install-staged", done.stdout)
            calls = ssh_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls), 1)
            self.assertIn(" piv ", f" {calls[0]} ")
            self.assertNotIn(" vip ", f" {calls[0]} ")
            self.assertFalse(lock_log.exists(), "host-lock must not run during --build-only")
            self.assertFalse(docker_log.exists(), "docker must not run when --builder piv")


if __name__ == "__main__":
    unittest.main()

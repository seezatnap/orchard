import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import upgrade


class Response(io.BytesIO):
    def geturl(self):
        return "https://github.com/release"


class Upgrade(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.current = self.root / "worker.pyz"
        self.backup = self.root / "backup"
        with zipfile.ZipFile(self.current, "w") as z:
            z.writestr("__main__.py", "signal.SIGUSR1, draining")
        self.data = b"worker"
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.meta = {
            "tag_name": "v1.2.3",
            "draft": False,
            "prerelease": False,
            "assets": [
                {
                    "name": "worker.pyz",
                    "size": len(self.data),
                    "digest": "sha256:" + self.digest,
                }
            ],
        }

    def fetch(self, data, pin=None):
        with patch(
            "urllib.request.urlopen",
            side_effect=[Response(json.dumps(self.meta).encode()), Response(data)],
        ):
            directory = self.root / "staged"
            directory.mkdir(exist_ok=True)
            return upgrade.download("linux", "1.2.3", directory, pin)

    def test_verified_download(self):
        self.assertEqual(self.fetch(self.data, self.digest).read_bytes(), self.data)

    def test_failed_integrity_preserves_installed(self):
        original = self.current.read_bytes()
        for data in (b"change", b"cut", b"oversize"):
            with self.assertRaises(ValueError):
                self.fetch(data)
            self.assertEqual(self.current.read_bytes(), original)
            (self.root / "staged/worker.pyz").unlink()

    def test_wrong_pin_or_release(self):
        with self.assertRaises(ValueError):
            self.fetch(self.data, "a" * 64)
        for field, value in [
            ("tag_name", "v9.9.9"),
            ("draft", True),
            ("prerelease", True),
            ("assets", []),
        ]:
            with self.assertRaises(ValueError):
                upgrade.asset_info(
                    dict(self.meta, **{field: value}), "v1.2.3", "worker.pyz"
                )
        with self.assertRaises(ValueError):
            upgrade.version("../other")

    def test_backup_recovery(self):
        with self.assertRaises(OSError):
            upgrade.replace(self.current, self.root / "missing", self.backup)
        self.assertTrue(self.current.exists())
        self.backup.write_bytes(b"keep")
        with self.assertRaises(ValueError):
            upgrade.replace(self.current, self.root / "missing", self.backup)
        self.assertEqual(self.backup.read_bytes(), b"keep")

    @patch("upgrade.sys.platform", "linux")
    @patch("upgrade.os.geteuid", return_value=0, create=True)
    @patch("upgrade.systemctl")
    def test_drain_failure_never_replaces(self, ctl, uid):
        current = self.current
        original = current.read_bytes()
        new = self.fetch(self.data)
        ctl.side_effect = ["active", str(current), "", "failed", "failed"]
        real = Path.stat

        def stat(p, *args, **kwargs):
            result = real(p, *args, **kwargs)
            if p == current:
                import os

                return os.stat_result((*result[:4], 0, *result[5:]))
            return result

        with (
            patch.object(Path, "stat", stat),
            self.assertRaisesRegex(ValueError, "Drain failed"),
        ):
            upgrade.install_linux(new, current, self.backup)
        self.assertEqual(current.read_bytes(), original)
        self.assertFalse(self.backup.exists())

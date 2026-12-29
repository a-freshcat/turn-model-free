import asyncio
import os
from pathlib import Path
import tempfile
import time
import unittest
import zipfile

import httpx

from desktop_update import apply_install, cleanup_stale_stages, stage_install
import web_api


class DesktopUpdateTests(unittest.TestCase):
    def test_install_and_rollback_preserve_account_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            stage, install = root / "stage", root / "install"
            stage.mkdir()
            install.mkdir()
            (install / "VERSION").write_text("1.5.5\n", encoding="ascii")
            for name in ("accounts.json", ".gateway-api-key", "launch_desktop.py"):
                (install / name).write_text("existing", encoding="ascii")

            archive_name = "turn-model-free-desktop-v1.7.0.zip"
            with zipfile.ZipFile(stage / archive_name, "w") as archive:
                prefix = "turn-model-free-desktop-v1.7.0/"
                archive.writestr(prefix + "package.json", '{"name":"turn-model-free","version":"1.7.0"}')
                for name in ("launch_desktop.py", "main.py", "codex_tls.pyd", "web/console.html",
                             "scripts/credential_sync.mjs", "accounts.json", ".gateway-api-key",
                             "vendor/channel-pack/pack.js"):
                    archive.writestr(prefix + "gateway/" + name, "new")
            destination, files = stage_install(stage, archive_name, install, "1.7.0")
            self.assertEqual(set(files), {
                "launch_desktop.py", "main.py", "codex_tls.pyd",
                "web/console.html", "scripts/credential_sync.mjs",
                "vendor/channel-pack/pack.js", "VERSION",
            })

            def reject_startup():
                self.assertEqual((install / "VERSION").read_text().strip(), "1.7.0")
                raise OSError("Synthetic startup failure")

            with self.assertRaises(OSError):
                apply_install(stage, destination, files, reject_startup)
            self.assertEqual((install / "VERSION").read_text().strip(), "1.5.5")
            self.assertFalse((install / "main.py").exists())
            self.assertFalse((install / "codex_tls.pyd").exists())
            for name in ("accounts.json", ".gateway-api-key", "launch_desktop.py"):
                self.assertEqual((install / name).read_text(), "existing")

    def test_latest_release_falls_back_to_redirect_when_api_rate_limited(self):
        async def run():
            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.host == "api.github.com":
                    return httpx.Response(403, json={"message": "API rate limit exceeded"})
                if request.url.host == "github.com" and request.url.path.endswith("/releases/latest"):
                    return httpx.Response(
                        302,
                        headers={"Location": "https://github.com/a-freshcat/turn-model-free/releases/tag/v1.7.0"},
                    )
                return httpx.Response(404)

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                tag, version, assets = await web_api.latest_release(client)
                self.assertEqual(tag, "v1.7.0")
                self.assertEqual(version, (1, 7, 0))
                self.assertEqual(assets, {})

        asyncio.run(run())

    def test_cleanup_stale_stages_removes_old_dirs_and_preserves_fresh_and_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            stale = root / ".gateway-update-stale1"
            stale.mkdir()
            (stale / "payload.bin").write_bytes(b"123456")
            old_ts = time.time() - 3600
            os.utime(stale, (old_ts, old_ts))

            fresh = root / ".gateway-update-fresh1"
            fresh.mkdir()
            (fresh / "worker.py").write_text("print('hi')", encoding="ascii")

            result_file = root / ".gateway-update-result.json"
            result_file.write_text('{"version":"1.7.3","status":"success"}', encoding="ascii")
            os.utime(result_file, (old_ts, old_ts))

            other_dir = root / "web"
            other_dir.mkdir()
            os.utime(other_dir, (old_ts, old_ts))

            removed = cleanup_stale_stages(root, max_age_seconds=60.0)
            self.assertEqual(removed, 1)
            self.assertFalse(stale.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(result_file.exists())
            self.assertTrue(other_dir.exists())

from pathlib import Path
import tempfile
import unittest
import zipfile

from desktop_update import apply_install, stage_install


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

            archive_name = "turn-model-free-desktop-v1.5.6.zip"
            with zipfile.ZipFile(stage / archive_name, "w") as archive:
                prefix = "turn-model-free-desktop-v1.5.6/"
                archive.writestr(prefix + "package.json", '{"name":"turn-model-free","version":"1.5.6"}')
                for name in ("launch_desktop.py", "main.py", "web/console.html",
                             "accounts.json", ".gateway-api-key", "vendor/channel-pack/pack.js"):
                    archive.writestr(prefix + "gateway/" + name, "new")
            destination, files = stage_install(stage, archive_name, install, "1.5.6")
            # 程序文件里的随包渠道运行时（vendor/）属于应用本身，应随更新一起安装；账号与密钥仍被排除。
            self.assertEqual(set(files), {"launch_desktop.py", "main.py", "web/console.html", "vendor/channel-pack/pack.js", "VERSION"})

            def reject_startup():
                self.assertEqual((install / "VERSION").read_text().strip(), "1.5.6")
                raise OSError("Synthetic startup failure")

            with self.assertRaises(OSError):
                apply_install(stage, destination, files, reject_startup)
            self.assertEqual((install / "VERSION").read_text().strip(), "1.5.5")
            self.assertFalse((install / "main.py").exists())
            self.assertFalse((install / "vendor/channel-pack/pack.js").exists())
            for name in ("accounts.json", ".gateway-api-key", "launch_desktop.py"):
                self.assertEqual((install / name).read_text(), "existing")

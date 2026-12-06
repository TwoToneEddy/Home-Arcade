import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from homearcade import runtimes


class RuntimeTests(unittest.TestCase):
    def test_input_detection(self):
        self.assertEqual(
            runtimes.game_input("longshot", ["dump/romfs/one", "dump/exefs/two"]),
            "dump",
        )
        self.assertEqual(runtimes.game_input("longshot", ["game.NX"]), "game.NX")
        self.assertEqual(
            runtimes.game_input("lantern", ["eboot.bin", "sce_sys/param.sfo"]), ""
        )
        for kind, files in (
            ("longshot", ["a.nup", "b.nup"]),
            ("lantern", ["file.exe"]),
            ("lantern", ["eboot.bin", ".homearcade/file"]),
        ):
            with self.subTest(files=files), self.assertRaises(ValueError):
                runtimes.game_input(kind, files)

    def test_platform_specific_lantern_archives_and_launch(self):
        for system in ("windows", "linux"):
            with self.subTest(system=system), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root / "CUSA03173"
                source.mkdir()
                (source / "eboot.bin").touch()
                archive = root / "artifact"
                if system == "windows":
                    entry = "engine/out/bb-start.exe"
                    with zipfile.ZipFile(archive, "w") as z:
                        z.writestr(r"BloodbornePC\engine\out\bb-start.exe", b"fixture")
                else:
                    entry = "lantern.sh"
                    with tarfile.open(archive, "w:gz") as tar:
                        file = tarfile.TarInfo("LanternEngine/lantern.sh")
                        file.size = 7
                        file.mode = 0o755
                        tar.addfile(file, io.BytesIO(b"fixture"))
                game = {"runtime": "lantern", "game_input": "CUSA03173", "args": []}
                with (
                    patch.object(runtimes, "artifact", return_value=archive),
                    patch.object(runtimes, "native_system", return_value=system),
                ):
                    runtimes.install(game, root, root, root / "cache", lambda _: None)
                    program = root / ".homearcade/lantern" / entry
                    self.assertTrue(program.is_file())
                    with patch.object(runtimes.subprocess, "run") as run:
                        runtimes.play(game, root)
                        cmd = run.call_args.args[0]
                        self.assertEqual(cmd[0], str(program))
                        self.assertEqual(cmd[-1], str(source))
                        self.assertEqual(
                            run.call_args.kwargs["env"]["BB_USER_DIR"],
                            str(root / ".homearcade/user"),
                        )

    def test_archive_rejects_parent_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "dest"
            target.mkdir()
            with zipfile.ZipFile(root / "archive", "w") as z:
                z.writestr(r"BloodbornePC\..\outside", b"invalid")
            with self.assertRaises(ValueError):
                runtimes.unpack_lantern(root / "archive", target, "windows")
            self.assertFalse((root / "outside").exists())

"""Run against a disposable Docker Compose project using a locally built release image."""

import hashlib
import importlib.util
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "host_updater", ROOT / "deploy/homearcade-update.py"
)
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


def run():
    template = (ROOT / "compose.yaml").read_text()
    # Fixture tags exist only on the local container engine. All health checks,
    # replacements, helper messages and volume reads use real containers.
    source = os.environ.get("TEST_IMAGE", "homearcade:local")
    compose = updater.compose
    for tag in ("v0.0.1", "v0.0.2", "v0.0.3"):
        subprocess.run(["docker", "tag", source, updater.IMAGE + tag], check=True)

    def pinned(tag):
        return template.replace("homearcade:local", updater.IMAGE + tag)

    def local_compose(*args, file=updater.COMPOSE):
        if args == ("pull", "server"):
            return
        return compose(*args, file=file)

    def exercise(tag, broken):
        config = pinned(tag)
        if broken:
            config = config.replace(
                "restart: unless-stopped",
                'restart: "no"\n    entrypoint: ["/bin/false"]',
            )
        data = config.encode()
        checksums = hashlib.sha256(data).hexdigest().encode() + b"  compose.yaml\n"

        def release_asset(url):
            return checksums if url.endswith("/SHA256SUMS") else data

        updater.report("poll")
        compose(
            "exec",
            "-T",
            "server",
            "python",
            "-c",
            "from pathlib import Path; from homearcade.updates import exchange; "
            f"exchange(Path('/var/lib/homearcade'),'queue','{tag}')",
        )
        with (
            patch.object(updater, "latest", return_value=tag),
            patch.object(updater, "get", side_effect=release_asset),
            patch.object(updater, "compose", local_compose),
        ):
            updater.tick()
        status = updater.report("poll")
        assert status["phase"] == ("failed" if broken else "done"), status
        assert updater.installed(updater.COMPOSE) == "v0.0.2"
        assert not updater.JOURNAL.exists()

    with tempfile.TemporaryDirectory() as directory:
        previous = Path.cwd()
        os.chdir(directory)
        try:
            updater.COMPOSE.write_text(pinned("v0.0.1"))
            updater.start(updater.COMPOSE)
            key = compose(
                "exec", "-T", "server", "sha256sum", "/var/lib/homearcade/pairing-key"
            )
            exercise("v0.0.2", False)
            exercise("v0.0.3", True)
            assert (
                compose(
                    "exec",
                    "-T",
                    "server",
                    "sha256sum",
                    "/var/lib/homearcade/pairing-key",
                )
                == key
            )
        finally:
            try:
                compose("down", "--volumes")
            finally:
                os.chdir(previous)


if __name__ == "__main__":
    os.environ["COMPOSE_PROJECT_NAME"] = "homearcade-updater-test"
    run()

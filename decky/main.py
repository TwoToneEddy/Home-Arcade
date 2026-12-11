"""Decky backend. RPC arguments go to the packaged client over stdin.

Decky runs this in its own Python, without our dependencies. So every operation starts the
bundled client (see homearcade/decky.py), which prints its result as a prefixed line.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import signal
import tempfile
from typing import Any
import uuid

import decky


class Plugin:
    """Methods without a leading underscore can be called from the plugin's interface."""

    def __init__(self) -> None:
        self.job: dict[str, Any] | None = None
        self.task: asyncio.Task[None] | None = None
        self.client_path: Path | None = None
        # Stops simultaneous first requests from copying the client twice.
        self.init_lock = asyncio.Lock()

    async def _client(self) -> Path:
        """Copy the bundled client to a permanent path on first use, and return that path."""
        async with self.init_lock:
            if self.client_path:
                return self.client_path
            if os.geteuid() == 0:
                raise RuntimeError("Home Arcade must run as the signed-in Steam user.")
            source = Path(decky.DECKY_PLUGIN_DIR) / "bin/HomeArcade.AppImage"
            target = Path(decky.DECKY_PLUGIN_RUNTIME_DIR) / "HomeArcade-Decky.AppImage"

            def prepare() -> None:
                target.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    dir=target.parent, delete=False
                ) as out:
                    temp = Path(out.name)
                try:
                    shutil.copyfile(source, temp)
                    temp.chmod(0o755)
                    temp.replace(target)
                finally:
                    temp.unlink(missing_ok=True)

            await asyncio.to_thread(prepare)
            self.client_path = target
            return target

    async def _invoke(
        self,
        payload: dict[str, Any],
        progress: Callable[..., object] | None = None,
    ) -> Any:
        """Send one request to the client and return its result.

        progress receives keyword arguments as the client reports them: message or percent.
        """
        env = os.environ.copy()
        # Decky is a PyInstaller program too. Without this, our client would mistake itself
        # for part of Decky, and would also pick up Decky's libraries.
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        if env.get("LD_LIBRARY_PATH_ORIG"):
            env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
        else:
            env.pop("LD_LIBRARY_PATH", None)
        proc = await asyncio.create_subprocess_exec(
            str(await self._client()),
            "decky",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024**2,
            env=env,
            start_new_session=True,
        )
        # Read errors at the same time, or a full pipe could block the client.
        errors = asyncio.create_task(proc.stderr.read())
        try:
            proc.stdin.write(json.dumps(payload).encode())
            await proc.stdin.drain()
            proc.stdin.close()
            result = None
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").rstrip()
                if line.startswith("HOMEARCADE_RESULT "):
                    result = json.loads(line.removeprefix("HOMEARCADE_RESULT "))
                elif progress and line.startswith("HOMEARCADE_PROGRESS "):
                    progress(message=line.removeprefix("HOMEARCADE_PROGRESS "))
                elif progress and line.startswith("HOMEARCADE_PERCENT "):
                    progress(percent=int(line.removeprefix("HOMEARCADE_PERCENT ")))
            if await proc.wait():
                message = (await errors).decode(errors="replace").strip().splitlines()
                raise RuntimeError(
                    message[-1] if message else "Home Arcade client exited unexpectedly"
                )
            if result is None:
                raise RuntimeError("The bundled Home Arcade client returned no result.")
            return result
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    # The client runs in its own process group, so this also stops its children.
                    os.killpg(proc.pid, signal.SIGTERM)
                await proc.wait()
            await errors

    async def request(self, payload: dict[str, Any]) -> Any:
        """Run a quick request. Long operations go through start instead."""
        if payload.get("action") not in {
            "catalog",
            "download_plugin",
            "discover_hosts",
            "pair_request",
            "pair_status",
            "pair_cancel",
            "shortcut",
            "attach",
            "grid_image",
            "ready",
            "removed",
            "sync",
            "save_start",
            "save_folder",
            "set_save_folder",
        }:
            raise ValueError("Unknown Home Arcade request")
        return await self._invoke(payload)

    async def start(self, action: str, gid: str, account: str) -> dict[str, Any]:
        """Begin an install, update or uninstall in the background and return its job."""
        if action not in {"install", "update", "uninstall"}:
            raise ValueError("Unknown game operation")
        if self.job:
            raise RuntimeError("Finish the current operation before starting another.")
        job = self.job = {
            "id": uuid.uuid4().hex,
            "action": action,
            "gid": gid,
            "account": account,
            "state": "working",
            "message": "Starting…",
        }

        async def work() -> None:
            try:
                await self._invoke(
                    {"action": action, "gid": gid, "account": account},
                    job.update,
                )
                job.update(state="done", message="Files ready")
            except Exception as exc:
                job.update(state="error", message=str(exc))

        self.task = asyncio.create_task(work())
        return job

    async def status(self) -> dict[str, Any] | None:
        """Return the current job, so that a reopened panel can pick up its progress."""
        return self.job

    async def acknowledge(self, job_id: str) -> None:
        """Forget a finished job once the interface has dealt with its result."""
        if self.job and self.job["id"] == job_id and self.job["state"] != "working":
            self.job = None

    async def _unload(self) -> None:
        """Stop any running operation when Decky unloads the plugin."""
        if self.task and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

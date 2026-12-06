"""Decky backend. RPC arguments go to the packaged client over stdin."""

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import signal
import tempfile
import uuid

import decky


class Plugin:
    def __init__(self):
        self.job = None
        self.task = None
        self.client_path = None
        self.init_lock = asyncio.Lock()

    async def _client(self):
        async with self.init_lock:
            if self.client_path:
                return self.client_path
            if os.geteuid() == 0:
                raise RuntimeError("Home Arcade must run as the signed-in Steam user.")
            source = Path(decky.DECKY_PLUGIN_DIR) / "bin/HomeArcade.AppImage"
            target = Path(decky.DECKY_PLUGIN_RUNTIME_DIR) / "HomeArcade-Decky.AppImage"

            def prepare():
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

    async def _invoke(self, payload, progress=None):
        env = os.environ.copy()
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
                    os.killpg(proc.pid, signal.SIGTERM)
                await proc.wait()
            await errors

    async def request(self, payload):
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
        }:
            raise ValueError("Unknown Home Arcade request")
        return await self._invoke(payload)

    async def start(self, action, gid, account):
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

        async def work():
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

    async def status(self):
        return self.job

    async def acknowledge(self, job_id):
        if self.job and self.job["id"] == job_id and self.job["state"] != "working":
            self.job = None

    async def _unload(self):
        if self.task and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

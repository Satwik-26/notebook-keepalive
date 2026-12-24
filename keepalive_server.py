"""Jupyter server that outlives VS Code and records every cell's output.

Started detached by extension.js. VS Code can close, crash or lose its
connection: the kernels keep running here and /keepalive/runs replays what was missed.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import nbformat
from jupyter_client.jsonutil import json_default
from jupyter_server.base.handlers import APIHandler
from jupyter_server.serverapp import ServerApp
from jupyter_server.services.kernels.kernelmanager import AsyncMappingKernelManager
from nbformat.v4 import output_from_msg
from tornado import web

# shortcut: runs live in memory, so a reboot loses them. Write them to disk if people ask.
MAX_RUNS = 500


class Recorder:
    """Turns one kernel's output messages into finished notebook outputs."""

    def __init__(self):
        self.runs = {}  # msg_id -> run, oldest first
        self.displays = {}  # display_id -> outputs that later updates must change
        self.notebook = None  # full path of the .ipynb file
        self.clear_next = set()  # runs waiting to be cleared by their next output

    def handle(self, msg):
        kind, content = msg["msg_type"], msg["content"]
        msg_id = msg["parent_header"].get("msg_id")

        if kind == "execute_input":
            # VS Code tells every kernel which file it belongs to, in setup code it runs first.
            if found := re.search(r'^__vsc_ipynb_file__ = (".*")$', content["code"], re.M):
                self.notebook = json.loads(found[1])
                return
            self.runs[msg_id] = {
                "id": msg_id, "code": content["code"], "count": content["execution_count"],
                "outputs": [], "done": False, "started": time.time(), "ended": None,
            }
            while len(self.runs) > MAX_RUNS:
                self.runs.pop(next(iter(self.runs)))
            return

        if kind == "update_display_data":  # e.g. a progress bar, possibly owned by an older cell
            for out in self.displays.get(content.get("transient", {}).get("display_id"), []):
                out["data"], out["metadata"] = content["data"], content["metadata"]
            return

        run = self.runs.get(msg_id)
        if run is None:
            return
        outputs = run["outputs"]

        if kind == "status" and content["execution_state"] == "idle":
            run["done"], run["ended"] = True, time.time()
        elif kind == "clear_output":
            if content.get("wait"):
                self.clear_next.add(msg_id)
            else:
                outputs.clear()
        elif kind in ("stream", "display_data", "execute_result", "error"):
            if msg_id in self.clear_next:
                self.clear_next.discard(msg_id)
                outputs.clear()
            last = outputs[-1] if outputs else {}
            if kind == "stream" and last.get("name") == content["name"]:
                last["text"] = apply_returns(last["text"] + content["text"])
                return
            out = dict(output_from_msg(msg))
            if kind == "stream":
                out["text"] = apply_returns(out["text"])
            outputs.append(out)
            display_id = content.get("transient", {}).get("display_id")
            if display_id:
                self.displays.setdefault(display_id, []).append(out)

    def kernel_stopped(self):
        for run in self.runs.values():
            if not run["done"]:
                run["done"], run["ended"] = True, time.time()


def apply_returns(text):
    """Keep only what a terminal would show after \\r, so tqdm bars stay one line."""
    head, newline, line = text.rpartition("\n")
    if "\r" not in line.rstrip("\r"):
        return text
    ending = "\r" if line.endswith("\r") else ""
    return head + newline + line.rstrip("\r").rsplit("\r", 1)[-1] + ending


class RecordingKernelManager(AsyncMappingKernelManager):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.recorders = {}
        self.taps = {}

    async def _async_start_kernel(self, **kwargs):
        spec = self.kernel_spec_manager.get_kernel_spec(kwargs.get("kernel_name") or self.default_kernel_name)
        if "ipykernel_launcher" in spec.argv:
            setup = Path(__file__).with_name("kernel_setup.py")
            kwargs["extra_arguments"] = [f"--IPKernelApp.exec_files={setup}"]
        kernel_id = await super()._async_start_kernel(**kwargs)
        if kernel_id not in self.recorders:
            recorder = self.recorders[kernel_id] = Recorder()
            session = self.get_kernel(kernel_id).session
            tap = self.taps[kernel_id] = self.connect_iopub(kernel_id)

            def on_message(parts):
                try:
                    _, parts = session.feed_identities(parts)
                    # No signature check: this socket is a second reader of the same messages.
                    recorder.handle(session.deserialize(parts, content=True))
                except Exception:
                    self.log.exception("keepalive: could not record a message")

            await self._wait_until_heard(kernel_id, tap)
            tap.on_recv(on_message)
            self.add_restart_callback(kernel_id, recorder.kernel_stopped, "restart")
            self.add_restart_callback(kernel_id, recorder.kernel_stopped, "dead")
        return kernel_id

    start_kernel = _async_start_kernel

    async def _wait_until_heard(self, kernel_id, tap):
        """Messages sent before our socket connects are gone for good, so prove it hears the kernel."""
        heard = asyncio.Event()
        tap.on_recv(lambda parts: heard.set())
        shell = self.connect_shell(kernel_id)
        try:
            for _ in range(60):
                self.get_kernel(kernel_id).session.send(shell, "kernel_info_request")
                try:
                    return await asyncio.wait_for(heard.wait(), 0.5)
                except asyncio.TimeoutError:
                    pass
            self.log.warning("keepalive: kernel %s is silent, early output may be missed", kernel_id)
        finally:
            shell.close()

    async def _async_restart_kernel(self, kernel_id, now=False):
        await super()._async_restart_kernel(kernel_id, now=now)
        self.recorders[kernel_id].kernel_stopped()

    restart_kernel = _async_restart_kernel

    async def _async_shutdown_kernel(self, kernel_id, now=False, restart=False):
        await super()._async_shutdown_kernel(kernel_id, now=now, restart=restart)
        if not restart and kernel_id in self.taps:
            self.taps.pop(kernel_id).close()
            self.recorders.pop(kernel_id)

    shutdown_kernel = _async_shutdown_kernel


class RunsHandler(APIHandler):
    @web.authenticated
    async def get(self):
        self.finish(json.dumps([
            {"kernel": kernel_id, "notebook": recorder.notebook, "runs": list(recorder.runs.values())}
            for kernel_id, recorder in self.kernel_manager.recorders.items()
        ], default=json_default))


class KeepaliveApp(ServerApp):
    def initialize(self, *args, **kwargs):
        super().initialize(*args, **kwargs)
        self.web_app.add_handlers(".*$", [(self.base_url + "keepalive/runs", RunsHandler)])


def main():
    info_file = sys.argv[1]
    # Become an orphan, so closing VS Code cannot take us down as one of its children.
    if sys.platform == "win32":
        if "--orphan" not in sys.argv:
            # The hidden console matters: without one, every kernel would open a window of its own.
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            subprocess.Popen([sys.executable, *sys.argv, "--orphan"], creationflags=flags,
                             stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr)
            return
    elif os.fork():
        os._exit(0)

    # Not an argument: other users could see those. Removed so notebooks do not see it either.
    token = os.environ.pop("KEEPALIVE_TOKEN")
    app = KeepaliveApp(
        ip="127.0.0.1", port=0, open_browser=False, allow_root=True,
        root_dir=os.path.expanduser("~"), kernel_manager_class=RecordingKernelManager,
    )
    # A crashed kernel comes back on the same ports, so the recorder stays connected to it.
    app.config.KernelRestarter.random_ports_until_alive = False
    app.initialize(argv=[])
    app.identity_provider.token = token
    tmp = info_file + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump({"url": f"http://127.0.0.1:{app.port}", "token": token, "pid": os.getpid()}, f)
    os.replace(tmp, info_file)
    app.start()


if __name__ == "__main__":
    main()

"""Jupyter server that outlives VS Code and records every cell's output.

Started detached by extension.js. VS Code can close, crash or lose its
connection: the kernels keep running here, and /keepalive/ replays what was missed.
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
import zmq
from jupyter_client.jsonutil import json_default
from jupyter_server.base.handlers import APIHandler
from jupyter_server.serverapp import ServerApp
from jupyter_server.services.kernels.connection.channels import ZMQChannelsWebsocketConnection
from jupyter_server.services.kernels.kernelmanager import AsyncMappingKernelManager
from nbformat.v4 import output_from_msg
from tornado import web


# shortcut: runs live in memory, so a reboot loses them. Write them to disk if people ask.
class Recorder:
    """Turns one kernel's output messages into finished notebook outputs."""

    def __init__(self):
        self.runs = {}  # msg_id -> run, oldest first
        self.displays = {}  # display_id -> (run, output) pairs that later updates must change
        self.notebook = None  # full path of the .ipynb file
        self.clear_next = set()  # runs waiting to be cleared by their next output
        self.heard = asyncio.Event()  # set by any message, so we know we are connected

    def handle(self, msg):
        kind, content = msg["msg_type"], msg["content"]
        msg_id = msg["parent_header"].get("msg_id")

        if kind == "execute_input":
            # VS Code tells every kernel which file it belongs to, in setup code it runs first.
            if found := re.search(r'^__vsc_ipynb_file__ = (".*")$', content["code"], re.M):
                self.notebook = json.loads(found[1])
                return
            # Only the latest run of a cell is ever restored, so rerunning it does not eat memory.
            self.runs = {id: run for id, run in self.runs.items() if run["code"] != content["code"]}
            self.runs[msg_id] = {
                "id": msg_id, "code": content["code"], "count": content["execution_count"],
                "outputs": [], "started": time.time(), "ended": None, "changes": 0, "saved": False,
            }
            return

        if kind == "update_display_data":  # e.g. a progress bar, possibly owned by an older cell
            for run, out in self.displays.get(content.get("transient", {}).get("display_id"), []):
                out["data"], out["metadata"] = content["data"], content["metadata"]
                run["changes"] += 1
            return

        run = self.runs.get(msg_id)
        if run is None:
            return
        outputs = run["outputs"]
        run["changes"] += 1

        if kind == "status" and content["execution_state"] == "idle":
            run["ended"] = time.time()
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
                add_text(last["text"], content["text"])
                return
            out = dict(output_from_msg(msg))
            if kind == "stream":
                out["text"] = add_text([""], content["text"])
            outputs.append(out)
            display_id = content.get("transient", {}).get("display_id")
            if display_id:
                self.displays.setdefault(display_id, []).append((run, out))

    def kernel_stopped(self):
        """The kernel crashed or was restarted. Say so, or a dead run would look like a finished one."""
        reason = "The kernel stopped while this cell was running."
        for run in self.runs.values():
            if not run["ended"]:
                run["ended"] = time.time()
                run["changes"] += 1
                run["outputs"].append({"output_type": "error", "ename": "KernelStopped", "evalue": reason,
                                       "traceback": [f"KernelStopped: {reason}"]})


def add_text(parts, new):
    """Append to a list of text parts whose last one is the unfinished line.

    Keeps only what a terminal would show after \\r, so a tqdm bar stays one line. Works on the last
    line alone, because rebuilding the whole text for every print gets slow in long runs.
    """
    *lines, last = (parts.pop() + new).split("\n")
    if lines:
        parts.append("".join(visible(line) + "\n" for line in lines))
    parts.append(visible(last) + ("\r" if last.endswith("\r") else ""))
    return parts


def visible(line):
    return line.rstrip("\r").rsplit("\r", 1)[-1]


class RecordingKernelManager(AsyncMappingKernelManager):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.recorders = {}
        self.taps = {}
        # Reconnect to a restarted kernel within 10 ms, before it can run anything we would miss.
        # shortcut: Windows itself retries only every 500 ms, so a cell run in the first second after a
        # crash is not recorded there. Hold back new cells until we hear the kernel if that ever matters.
        self.context.setsockopt(zmq.RECONNECT_IVL, 10)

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
                recorder.heard.set()
                try:
                    _, parts = session.feed_identities(parts)
                    # No signature check: this socket is a second reader of the same messages.
                    recorder.handle(session.deserialize(parts, content=True))
                except Exception:
                    self.log.exception("keepalive: could not record a message")

            tap.on_recv(on_message)
            await self._wait_until_heard(kernel_id)
            self.add_restart_callback(kernel_id, recorder.kernel_stopped, "restart")
            self.add_restart_callback(kernel_id, recorder.kernel_stopped, "dead")
        return kernel_id

    start_kernel = _async_start_kernel

    async def _wait_until_heard(self, kernel_id):
        """Messages sent before our socket connects are gone for good, so prove it hears the kernel."""
        heard = self.recorders[kernel_id].heard
        heard.clear()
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
        await self._wait_until_heard(kernel_id)

    restart_kernel = _async_restart_kernel

    async def _async_shutdown_kernel(self, kernel_id, now=False, restart=False):
        await super()._async_shutdown_kernel(kernel_id, now=now, restart=restart)
        if not restart and kernel_id in self.taps:
            self.taps.pop(kernel_id).close()
            self.recorders.pop(kernel_id)

    shutdown_kernel = _async_shutdown_kernel


class OwnMessagesConnection(ZMQChannelsWebsocketConnection):
    """Shows a window the output of the runs it started itself. The recorder delivers all others.

    If the Jupyter extension saw output of a run from before VS Code closed, it would take over that
    cell. Filling in the missed output replaces the cell, which it then takes for a deleted cell, and
    it interrupts the kernel in the middle of the run.
    """

    def handle_outgoing_message(self, stream, outgoing_msg):
        _, parts = self.session.feed_identities(outgoing_msg)
        kind = self.session.unpack(parts[1])["msg_type"]
        started_by = self.session.unpack(parts[2]).get("session")
        if kind == "status" or not started_by or started_by == self.session.session:
            super().handle_outgoing_message(stream, outgoing_msg)


class RunsHandler(APIHandler):
    """Every kernel and what it ran. Leaves out the outputs, because this is asked every 2 seconds."""

    @web.authenticated
    async def get(self):
        self.finish(json.dumps([
            {"kernel": kernel_id, "notebook": recorder.notebook,
             "runs": [{key: run[key] for key in run if key != "outputs"} for run in recorder.runs.values()]}
            for kernel_id, recorder in self.kernel_manager.recorders.items()
        ]))


class RunHandler(APIHandler):
    """One run: read its outputs, or mark it as saved so it is never restored again."""

    def find(self, kernel_id, run_id):
        try:
            return self.kernel_manager.recorders[kernel_id].runs[run_id]
        except KeyError:
            raise web.HTTPError(404) from None

    @web.authenticated
    async def get(self, kernel_id, run_id):
        self.finish(json.dumps(self.find(kernel_id, run_id), default=json_default))

    @web.authenticated
    async def delete(self, kernel_id, run_id):
        run = self.find(kernel_id, run_id)
        run["saved"] = True
        run["outputs"].clear()
        self.set_status(204)
        self.finish()


class KeepaliveApp(ServerApp):
    def initialize(self, *args, **kwargs):
        super().initialize(*args, **kwargs)
        self.web_app.add_handlers(".*$", [
            (self.base_url + "keepalive/runs", RunsHandler),
            (self.base_url + "keepalive/runs/([^/]+)/([^/]+)", RunHandler),
        ])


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
        kernel_websocket_connection_class=OwnMessagesConnection,
    )
    # A crashed kernel comes back on the same ports, so the recorder stays connected to it.
    app.config.KernelRestarter.random_ports_until_alive = False
    # Jupyter would keep a second copy of everything while VS Code is closed.
    app.config.MappingKernelManager.buffer_offline_messages = False
    # Jupyter drops output above 1 MB a second, which big plots reach. VS Code's own kernels do not.
    app.config.ZMQChannelsWebsocketConnection.limit_rate = False
    # The user's own Jupyter settings (a password, https, another port) would break us.
    os.environ["JUPYTER_NO_CONFIG"] = "1"
    app.initialize(argv=[])
    del os.environ["JUPYTER_NO_CONFIG"]
    app.identity_provider.token = token

    def say_ready():
        # app.port is still 0 in older Jupyter servers, so ask the socket.
        port = next(iter(app.http_server._sockets.values())).getsockname()[1]
        tmp = info_file + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"url": f"http://127.0.0.1:{port}", "token": token}, f)
        os.replace(tmp, info_file)

    app.io_loop.add_callback(say_ready)  # runs once the server is really listening
    app.start()


if __name__ == "__main__":
    main()

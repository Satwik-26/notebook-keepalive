"""Kills the client mid-run and checks that nothing it missed was lost.

Run: pip install jupyter_server ipykernel websocket-client pytest && pytest test
"""
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
import requests
import websocket

SERVER = Path(__file__).parent.parent / "keepalive_server.py"
CELL = """
import sys, time
from IPython.display import display, clear_output, HTML
bar = display("0%", display_id=True)
for i in range(4):
    print("epoch", i, flush=True)
    sys.stderr.write(f"\\rstep {i}"); sys.stderr.flush()
    bar.update(f"{(i + 1) * 25}%")
    time.sleep(0.5)
display(HTML("<b>plot</b>"))
1 / 0
"""


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    folder = tmp_path_factory.mktemp("keepalive")
    info = folder / "info.json"
    # A user with their own Jupyter settings, which must not reach us.
    (folder / "jupyter_server_config.py").write_text("c.ServerApp.base_url = '/hub/'\nc.ServerApp.port = 1\n")
    subprocess.Popen([sys.executable, SERVER, info], env={**os.environ, "KEEPALIVE_TOKEN": "tok", "JUPYTER_CONFIG_DIR": str(folder)},
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        if info.exists():
            break
        time.sleep(0.1)
    url = json.loads(info.read_text())["url"]
    http = requests.Session()
    http.trust_env = False
    http.headers["Authorization"] = "token tok"
    for _ in range(50):
        try:
            http.get(url + "/api/status", timeout=1)
            break
        except requests.ConnectionError:
            time.sleep(0.1)
    yield url, http
    try:
        http.post(url + "/api/shutdown")
    except requests.ConnectionError:
        pass  # the last test already stopped it


@pytest.fixture
def kernel(server, request):
    url, http = server
    body = {"path": f"{uuid.uuid4()}.ipynb", "name": "nb", "type": "notebook", "kernel": {"name": "python3"}}
    session = http.post(url + "/api/sessions", json=body).json()
    yield session
    if "stop" not in request.node.name:
        http.delete(f"{url}/api/sessions/{session['id']}")


def connect(url, kernel_id, session="s"):
    """Open the connection a VS Code window would."""
    return websocket.create_connection(
        f"{url.replace('http', 'ws')}/api/kernels/{kernel_id}/channels?token=tok&session_id={session}",
        http_no_proxy=["127.0.0.1"], timeout=20)


def request(ws, code, session="s"):
    ws.send(json.dumps({
        "channel": "shell", "parent_header": {}, "metadata": {},
        "header": {"msg_id": uuid.uuid4().hex, "msg_type": "execute_request", "session": session, "username": "", "version": "5.3"},
        "content": {"code": code, "silent": False, "store_history": True, "allow_stdin": False},
    }))


def send(url, kernel_id, code):
    """Run code like VS Code does, then vanish without waiting for the answer."""
    ws = connect(url, kernel_id)
    request(ws, code)
    while json.loads(ws.recv())["msg_type"] != "execute_input":
        pass
    ws.sock.close()  # no goodbye, like a dropped wifi


def runs(server, session, count=1):
    """Waits for the kernel to finish, then returns its runs with their outputs."""
    url, http = server
    kernel_id = session["kernel"]["id"]
    for _ in range(100):
        [found] = [n["runs"] for n in http.get(url + "/keepalive/runs").json() if n["kernel"] == kernel_id]
        if len(found) >= count and all(run["ended"] for run in found):
            full = [http.get(f"{url}/keepalive/runs/{kernel_id}/{run['id']}").json() for run in found]
            for run in full:
                for output in run["outputs"]:
                    if output["output_type"] == "stream":
                        output["text"] = "".join(output["text"])
            return full
        time.sleep(0.1)
    raise AssertionError(f"runs never finished: {found}")


def test_everything_missed_is_kept(server, kernel):
    send(server[0], kernel["kernel"]["id"], CELL)
    [run] = runs(server, kernel)
    outputs = run["outputs"]
    assert outputs[0]["data"]["text/plain"] == "'100%'"
    text = {o["name"]: "" for o in outputs if o["output_type"] == "stream"}
    for o in outputs:
        if o["output_type"] == "stream":
            text[o["name"]] += o["text"]
    assert text["stdout"] == "epoch 0\nepoch 1\nepoch 2\nepoch 3\n"
    assert "step 3" in text["stderr"]
    assert outputs[-2]["data"]["text/html"] == "<b>plot</b>"
    assert outputs[-1]["ename"] == "ZeroDivisionError"


def test_clear_output_and_progress_bar(server, kernel):
    send(server[0], kernel["kernel"]["id"],
         "import sys\nfrom IPython.display import clear_output\nprint('old')\nclear_output(wait=True)\n"
         "for i in range(3):\n    sys.stdout.write(f'\\r{i}/3'); sys.stdout.flush()")
    [run] = runs(server, kernel)
    assert [o["text"] for o in run["outputs"]] == ["2/3"]


def test_a_long_log_stays_fast(server, kernel):
    send(server[0], kernel["kernel"]["id"],
         "for i in range(20000):\n    print('x' * 100, i, flush=i % 10 == 0)")
    [run] = runs(server, kernel)
    [output] = run["outputs"]
    assert output["text"].count("\n") == 20000


def test_only_the_latest_run_of_a_cell_is_kept(server, kernel):
    for _ in range(2):
        send(server[0], kernel["kernel"]["id"], "print('again')")
    for _ in range(50):
        [run] = runs(server, kernel)
        if run["count"] == 2:
            return
        time.sleep(0.1)
    raise AssertionError("the second run never replaced the first")


def test_saved_runs_give_their_memory_back(server, kernel):
    url, http = server
    send(url, kernel["kernel"]["id"], "print('saved')")
    [run] = runs(server, kernel)
    assert http.delete(f"{url}/keepalive/runs/{kernel['kernel']['id']}/{run['id']}").status_code == 204
    [run] = runs(server, kernel)
    assert run["saved"] and run["outputs"] == []


def test_big_output_is_not_cut(server, kernel):
    """Jupyter drops output above 1 MB a second unless told not to."""
    ws = connect(server[0], kernel["kernel"]["id"])
    request(ws,
         "from IPython.display import HTML, display\nfor i in range(8): display(HTML('x' * 1_000_000))\nprint('end')")
    seen = 0
    while True:
        content = json.loads(ws.recv())["content"]
        seen += "data" in content and "text/html" in content["data"]
        if content.get("text") == "end\n":
            break
    assert seen == 8


def test_a_reopened_window_is_not_sent_old_runs(server, kernel):
    """The Jupyter extension would take over the cell, and then interrupt the run by mistake."""
    url, kernel_id = server[0], kernel["kernel"]["id"]
    send(url, kernel_id, "import time\nfor i in range(10): print(i, flush=True); time.sleep(0.1)")
    ws = connect(url, kernel_id, "reopened")
    request(ws, "print('new')", "reopened")  # waits for the old run to end
    seen = set()
    while True:
        message = json.loads(ws.recv())
        seen.add(message["parent_header"].get("session"))
        if message["content"].get("text") == "new\n":
            break
    assert "reopened" in seen and "s" not in seen


def test_a_crash_is_reported_and_the_next_run_is_recorded(server, kernel):
    url, kernel_id = server[0], kernel["kernel"]["id"]
    send(url, kernel_id, "import os, time; print('before', flush=True); time.sleep(0.5); os._exit(1)")
    [run] = runs(server, kernel)
    assert run["outputs"][0]["text"] == "before\n"
    assert run["outputs"][-1]["ename"] == "KernelStopped"
    if sys.platform == "win32":
        time.sleep(2)  # see RECONNECT_IVL
    send(url, kernel_id, "print('back')")
    assert runs(server, kernel, count=2)[-1]["outputs"][0]["text"] == "back\n"


def test_a_restart_keeps_recording(server, kernel):
    url, http = server
    kernel_id = kernel["kernel"]["id"]
    send(url, kernel_id, "import time; time.sleep(60)")
    http.post(f"{url}/api/kernels/{kernel_id}/restart")
    [run] = runs(server, kernel)
    assert run["outputs"][-1]["ename"] in ("KernelStopped", "KeyboardInterrupt")
    send(url, kernel_id, "print('back')")
    assert runs(server, kernel, count=2)[-1]["outputs"][0]["text"] == "back\n"


def test_learns_the_notebook_path(server, kernel):
    url, http = server
    send(url, kernel["kernel"]["id"], '__vsc_ipynb_file__ = "C:\\\\work\\\\train.ipynb"\nx = 1')
    for _ in range(50):
        [found] = [n for n in http.get(url + "/keepalive/runs").json() if n["kernel"] == kernel["kernel"]["id"]]
        if found["notebook"]:
            break
        time.sleep(0.1)
    assert found["notebook"] == "C:\\work\\train.ipynb"
    assert found["runs"] == []  # VS Code's own setup code is not a cell


def test_files_next_to_the_notebook_open(server, kernel, tmp_path):
    folder = tmp_path / "งาน data"
    folder.mkdir()
    (folder / "data.csv").write_text("hello")
    url, kernel_id = server[0], kernel["kernel"]["id"]
    send(url, kernel_id, "__vsc_ipynb_file__ = " + json.dumps(str(folder / "a.ipynb"), ensure_ascii=False))
    send(url, kernel_id, "import os; print(open('data.csv').read(), 'KEEPALIVE_TOKEN' in os.environ)")
    [run] = runs(server, kernel)
    assert run["outputs"][0].get("text") == "hello False\n", run["outputs"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_no_window_pops_up(server, kernel):
    send(server[0], kernel["kernel"]["id"],
         "import ctypes; window = ctypes.windll.kernel32.GetConsoleWindow()\n"
         "print(bool(window and ctypes.windll.user32.IsWindowVisible(window)))")
    [run] = runs(server, kernel)
    assert run["outputs"][0].get("text") == "False\n", run["outputs"]


def test_needs_the_token(server):
    import urllib.error
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with pytest.raises(urllib.error.HTTPError) as error:
        opener.open(server[0] + "/keepalive/runs")
    assert error.value.code == 403


def test_stop_ends_the_kernels_too(server, kernel):
    """Runs last: it stops the shared server."""
    url, http = server
    send(url, kernel["kernel"]["id"], "import os; print(os.getpid())")
    [run] = runs(server, kernel)
    http.post(url + "/api/shutdown")
    for _ in range(100):
        if not alive(int(run["outputs"][0]["text"])):
            return
        time.sleep(0.1)
    raise AssertionError("the kernel is still running")


def alive(pid):
    if sys.platform == "win32":
        return str(pid) in subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False

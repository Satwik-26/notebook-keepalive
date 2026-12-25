# Notebook Keepalive

![A notebook after VS Code was killed and reopened](docs/preview.png)

Close VS Code in the middle of a training run. Open it again. The run is still going, your variables are
still there, and every line, plot and error you missed is in the notebook.

VS Code's own notebooks stop when the window closes. People have asked for this
[since 2020](https://github.com/microsoft/vscode-jupyter/issues/3998).

## Use it

1. Install the `.vsix` file: Extensions panel, `...` menu, **Install from VSIX**.
2. Open a notebook and click **Select Kernel**.
3. Pick **Keep Running When VS Code Closes**.

The status bar shows how many notebooks are being kept alive. Click it to stop them and free their memory.
They stay alive until you do that or restart the computer.

## How it works

- `extension.js` starts a small Jupyter server that is not tied to VS Code, and offers it as a kernel.
- `keepalive_server.py` is that server. It listens to each kernel and records every cell's output.
- `kernel_setup.py` moves each kernel to the notebook's folder, so `open("data.csv")` works.
- When you reopen the notebook, the extension asks for the recording and fills in what you missed.
  `catchup.js` matches each recorded run to its cell by comparing the code.

The server only listens on your own computer and needs a random token.

## Limits

- Every change is tested in real VS Code on Windows and Linux. macOS runs the recorder tests only.
- Save a new notebook before you run it. If you rename one while it runs, its output is not restored.
- Variables from a `.env` file are not loaded.
- A reboot stops the run and loses the recording.
- If two cells have exactly the same code, neither is filled in, because it can't tell which one ran.
- A cell you edited while it was running is not filled in.
- Interactive widgets are not restored.

## Test

```
pip install jupyter_server ipykernel websocket-client requests pytest
pytest test
npm test
```

The full test opens VS Code, kills it mid-run, reopens it and checks the notebook:

```
npm ci
npx vsce package -o keepalive.vsix
node test/e2e.js
```

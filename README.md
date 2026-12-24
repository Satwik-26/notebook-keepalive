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

To free the memory, run **Notebook Keepalive: Stop All Background Kernels** from the command palette.
Kernels stay alive until you do that or restart the computer.

## How it works

- `extension.js` starts a small Jupyter server that is not tied to VS Code, and offers it as a kernel.
- `keepalive_server.py` is that server. It listens to each kernel and records every cell's output.
- When you reopen the notebook, the extension asks for the recording and fills in what you missed.
  `catchup.js` matches each recorded run to its cell by comparing the code.

The server only listens on your own computer and needs a random token.

## Limits

- Tested on Linux with code-server (VS Code 1.117 in a browser). Not tested on Windows or macOS yet.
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

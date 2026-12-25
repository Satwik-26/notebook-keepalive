# Notebook Keepalive

Close VS Code in the middle of a training run. Open it again. The run is still going, your variables are
still there, and every line, plot and error you missed is in the notebook.

![VS Code is closed in the middle of a training run. When it opens again, the run has carried on and the plot is there](docs/demo.gif)

## Use it

1. Install **Notebook Keepalive**.
2. Open a notebook and click **Select Kernel**.
3. Pick **Keep Running When VS Code Closes**, then your Python.

Run your cells as usual. Close VS Code whenever you like, or let it crash.

The status bar shows how many notebooks are being kept alive. Click it to stop them and free their memory.
They stay alive until you do that or restart the computer.

If VS Code asks for a kernel when you come back, pick the one with your notebook's name.

## Why it exists

VS Code's own notebooks stop when the window closes. Keeping them running is the
[most upvoted open request](https://github.com/microsoft/vscode-jupyter/issues?q=is%3Aissue%20is%3Aopen%20sort%3Areactions-%2B1-desc)
in Microsoft's Jupyter extension:

- [Issue 3998](https://github.com/microsoft/vscode-jupyter/issues/3998) has been open since November 2020, with
  332 upvotes and 105 comments. The next most wanted request has 156 upvotes. (Counted on 25 December 2026.)
- People keep asking again: [at PyCon 2022](https://github.com/microsoft/vscode-jupyter/issues/9949),
  [in 2023](https://github.com/microsoft/vscode-jupyter/issues/13155),
  [in May 2024](https://github.com/microsoft/vscode-jupyter/issues/15707) and
  [once more that month](https://github.com/microsoft/vscode-jupyter/issues/15723).

The usual workaround is to run a Jupyter server yourself in tmux. That keeps the run going, but the output
printed while you were away never reaches the notebook. This extension records it.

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
- It has not been tried over Remote-SSH yet.

Found a bug? [Open an issue](https://github.com/Satwik-26/notebook-keepalive/issues).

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

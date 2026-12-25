const vscode = require("vscode");
const { spawn, execFile } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const path = require("path");
const { promisify } = require("util");
const { matchRuns, outputItems } = require("./catchup");

const run = promisify(execFile);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const opened = Date.now() / 1000;
const taken = new WeakSet(); // cells the Jupyter extension ran in this window. Replacing one interrupts the kernel.
let storage, log;

async function activate(context) {
  storage = context.globalStorageUri.fsPath;
  fs.mkdirSync(storage, { recursive: true });
  log = vscode.window.createOutputChannel("Notebook Keepalive");

  const jupyter = await vscode.extensions.getExtension("ms-toolsai.jupyter").activate();
  const servers = jupyter.createJupyterServerCollection("keepalive", "Keep Running When VS Code Closes", {
    provideJupyterServers: listServers,
    resolveJupyterServer: async (server) => {
      if (vscode.window.activeNotebookEditor?.notebook.isUntitled) {
        vscode.window.showWarningMessage("Save this notebook before you run it. Missed output can't be restored to an unsaved notebook.");
      }
      const { url, token } = await ensureServer(server.id);
      return { ...server, connectionInformation: { baseUrl: vscode.Uri.parse(url), token } };
    },
  });
  context.subscriptions.push(log, servers,
    vscode.workspace.onDidChangeNotebookDocument((event) => {
      for (const change of event.cellChanges) if (change.executionSummary) taken.add(change.cell);
    }),
    vscode.commands.registerCommand("notebookKeepalive.stop", stopNotebooks));
  keepCaughtUp(context);
}

/** Fills in output that arrived while VS Code was closed, and shows what is still running. */
async function keepCaughtUp(context) {
  let closed = false;
  const status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left);
  status.command = "notebookKeepalive.stop";
  status.tooltip = "Notebooks kept running by Notebook Keepalive. Click to stop them.";
  context.subscriptions.push(status, { dispose: () => (closed = true) });
  const restored = new Map(); // run id -> how many changes of it the notebook already shows
  while (!closed) {
    try {
      const kernels = await backgroundKernels();
      const busy = kernels.filter(isBusy).length;
      status.text = busy ? `$(sync~spin) ${busy} running in background` : `$(circle-outline) ${kernels.length} kept alive`;
      kernels.length ? status.show() : status.hide();
      for (const kernel of kernels) {
        const doc = vscode.workspace.notebookDocuments.find((d) => !d.isUntitled && isSameFile(d, kernel.notebook));
        if (doc) await restore(doc, kernel, restored);
      }
    } catch (error) {
      log.appendLine(String(error.stack ?? error));
    }
    await sleep(2000);
  }
}

const isBusy = (kernel) => kernel.runs.some((run) => !run.ended);
const isSameFile = (doc, file) => file && doc.uri.fsPath === vscode.Uri.file(file).fsPath;

async function restore(doc, kernel, restored) {
  const cells = doc.getCells();
  for (const { index, run } of matchRuns(cells.map((cell) => cell.document.getText()), kernel.runs)) {
    if (run.saved) continue;
    const route = `/keepalive/runs/${kernel.kernel}/${run.id}`;
    // The Jupyter extension shows runs started in this window, so only older ones are ours to restore.
    if (run.started < opened && !taken.has(cells[index]) && restored.get(run.id) !== run.changes) {
      const { outputs } = await (await call(kernel.server, route)).json();
      await fillIn(doc, cells[index], { ...run, outputs });
      restored.set(run.id, run.changes);
    } else if (run.ended && !doc.isDirty && Date.now() / 1000 - run.ended > 5) {
      // It is in the file now. Until then we keep it, in case VS Code dies before saving.
      await call(kernel.server, route, { method: "DELETE" });
    }
  }
}

async function fillIn(doc, cell, run) {
  // The user may have edited, moved or deleted the cell while we fetched its outputs.
  if (cell.index < 0 || taken.has(cell) || cell.document.getText() !== run.code) return;
  const outputs = run.outputs.map(toVsCodeOutput);
  if (JSON.stringify(outputs.map(contents)) === JSON.stringify(cell.outputs.map(contents))) return;

  const data = new vscode.NotebookCellData(cell.kind, run.code, cell.document.languageId);
  data.metadata = { ...cell.metadata, execution_count: run.count };
  data.outputs = outputs;
  data.executionSummary = {
    executionOrder: run.count,
    ...(run.ended && {
      success: !run.outputs.some((output) => output.output_type === "error"),
      timing: { startTime: run.started * 1000, endTime: run.ended * 1000 },
    }),
  };
  const edit = new vscode.WorkspaceEdit();
  edit.set(doc.uri, [vscode.NotebookEdit.replaceCells(new vscode.NotebookRange(cell.index, cell.index + 1), [data])]);
  await vscode.workspace.applyEdit(edit);
}

const contents = (output) => output.items.map((item) => [item.mime, Buffer.from(item.data).toString("base64")]);

function toVsCodeOutput(output) {
  const { NotebookCellOutput: Output, NotebookCellOutputItem: Item } = vscode;
  const metadata = { outputType: output.output_type, metadata: output.metadata };
  if (output.output_type === "stream") return new Output([Item[output.name](output.text.join(""))], metadata);
  if (output.output_type === "error") {
    const error = { name: output.ename, message: output.evalue, stack: output.traceback.join("\n") };
    return new Output([Item.error(error)], { ...metadata, originalError: output });
  }
  if (output.execution_count) metadata.executionCount = output.execution_count;
  return new Output(outputItems(output).map(([mime, data]) => new Item(data, mime)), metadata);
}

async function pythonPath() {
  const python = await vscode.extensions.getExtension("ms-python.python").activate();
  const resource = vscode.window.activeNotebookEditor?.notebook.uri;
  const chosen = python.environments.getActiveEnvironmentPath(resource);
  const details = await python.environments.resolveEnvironment(chosen);
  const file = details?.executable.uri?.fsPath;
  if (!file) throw new Error("Pick a Python interpreter first (Python: Select Interpreter).");
  return file;
}

/**
 * What activating the environment would set. Without it, conda packages on Windows cannot find
 * their DLLs, and !pip in a notebook installs into some other Python.
 */
function environment(python) {
  const windows = process.platform === "win32";
  const folder = path.dirname(python);
  const prefix = windows && path.basename(folder).toLowerCase() !== "scripts" ? folder : path.dirname(folder);
  const conda = fs.existsSync(path.join(prefix, "conda-meta"));
  if (!conda && !fs.existsSync(path.join(prefix, "pyvenv.cfg"))) return process.env;

  const folders = conda && windows
    ? [prefix, ...["Library/mingw-w64/bin", "Library/usr/bin", "Library/bin", "Scripts"].map((f) => path.join(prefix, f))]
    : [folder];
  const env = { ...process.env, [conda ? "CONDA_PREFIX" : "VIRTUAL_ENV"]: prefix };
  const name = Object.keys(env).find((key) => key.toUpperCase() === "PATH") ?? "PATH"; // "Path" on Windows
  env[name] = [...folders, env[name]].join(path.delimiter);
  return env;
}

async function call(info, route, options = {}) {
  const response = await fetch(info.url + route, {
    ...options, headers: { Authorization: `token ${info.token}` }, signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw Object.assign(new Error(`${route}: ${response.status}`), { status: response.status });
  return response;
}

/** The background servers that are alive. Throws if one is only slow, so nobody starts a second one. */
async function runningServers(prefix = "server-") {
  const names = fs.readdirSync(storage).filter((name) => name.startsWith(prefix) && name.endsWith(".json"));
  const servers = await Promise.all(names.map(async (name) => {
    const file = path.join(storage, name);
    try {
      const info = JSON.parse(fs.readFileSync(file, "utf8"));
      await call(info, "/api/status");
      return { ...info, id: name.split("-")[1] };
    } catch (error) {
      if (error.cause?.code !== "ECONNREFUSED" && !error.status && error.code !== "ENOENT") throw error;
      fs.rmSync(file, { force: true }); // stopped, or gone since a reboot
    }
  }));
  return servers.filter(Boolean);
}

async function backgroundKernels() {
  const lists = await Promise.all((await runningServers()).map(async (server) =>
    (await (await call(server, "/keepalive/runs")).json()).map((kernel) => ({ ...kernel, server }))));
  return lists.flat();
}

/** One server per Python and per version of us: an update must not reuse the old server. */
const serverId = (python) =>
  crypto.createHash("sha256").update(python + require("./package.json").version).digest("hex").slice(0, 12);
const PICK_PYTHON = "pick";

/**
 * The server for the chosen Python, and all that are still running. VS Code remembers the id with the
 * notebook, so a run is found again even if the chosen Python changed or we were updated meanwhile.
 */
async function listServers() {
  const label = (python) => { // "my-project/.venv" for /home/me/my-project/.venv/bin/python
    const folders = python.split(/[\\/]/).slice(0, -1).filter((name) => !/^(bin|scripts)$/i.test(name));
    return `Keepalive (${folders.slice(-2).join("/")})`;
  };
  const list = new Map((await runningServers()).map(({ id, python }) => [id, { id, label: label(python) }]));
  const python = await pythonPath().catch(() => undefined);
  if (python) list.set(serverId(python), { id: serverId(python), label: label(python) });
  return list.size ? [...list.values()] : [{ id: PICK_PYTHON, label: "Keepalive (no Python chosen yet)" }];
}

const starting = new Map();
function ensureServer(id) {
  if (!starting.has(id)) starting.set(id, startServer(id).finally(() => starting.delete(id)));
  return starting.get(id);
}

async function startServer(id) {
  const [alive] = await runningServers(`server-${id}-`);
  if (alive) return alive;

  const python = await pythonPath();
  if (id !== serverId(python) && id !== PICK_PYTHON) throw new vscode.CancellationError(); // it was stopped
  const env = environment(python);
  await ensurePackages(python, env);
  // A name of its own, so two windows starting at once cannot overwrite each other's server.
  const base = path.join(storage, `server-${serverId(python)}-` + crypto.randomBytes(4).toString("hex"));
  const out = fs.openSync(`${base}.log`, "w");
  spawn(python, [path.join(__dirname, "keepalive_server.py"), `${base}.json`], {
    detached: true, stdio: ["ignore", out, out], windowsHide: true,
    env: { ...env, KEEPALIVE_TOKEN: crypto.randomBytes(24).toString("hex") },
  }).on("error", (error) => log.appendLine(String(error))).unref();
  fs.closeSync(out);

  for (let i = 0; i < 240; i++) {
    await sleep(250);
    if (!fs.existsSync(`${base}.json`)) continue;
    const info = JSON.parse(fs.readFileSync(`${base}.json`, "utf8"));
    if (await call(info, "/api/status").catch(() => false)) return info;
  }
  throw new Error(`The background server did not start. Its log is at ${base}.log`);
}

async function ensurePackages(python, env) {
  const packages = ["jupyter_server>=2", "ipykernel"];
  const check = () => run(python, ["-c", "import ipykernel, jupyter_server; assert jupyter_server.version_info[0] >= 2"], { env });
  try {
    await check();
  } catch {
    const choice = await vscode.window.showWarningMessage(
      `Notebook Keepalive needs ${packages.join(" and ")} in ${python}.`, { modal: true }, "Install", "Use Another Python");
    if (choice === "Use Another Python") {
      await vscode.commands.executeCommand("python.setInterpreter");
      throw new vscode.CancellationError(); // the kernel list now offers that one
    }
    if (choice !== "Install") throw new vscode.CancellationError();
    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Notification, title: `Installing ${packages.join(" and ")}` },
      async () => {
        try {
          await run(python, ["-m", "pip", "install", ...packages], { env });
        } catch (error) {
          log.appendLine(String(error));
          // Environments made by uv have no pip.
          await run("uv", ["pip", "install", "--python", python, ...packages], { env }).catch(() => {
            throw new Error(`Could not install them. Install ${packages.join(" and ")} into ${python} yourself, then try again. ${error.stderr ?? ""}`);
          });
        }
      });
    await check();
  }
}

async function stopNotebooks() {
  const kernels = await backgroundKernels();
  if (!kernels.length) return vscode.window.showInformationMessage("No notebooks are running in the background.");
  const picked = await vscode.window.showQuickPick(kernels.map((kernel) => ({
    label: kernel.notebook ? path.basename(kernel.notebook) : "Unknown notebook",
    description: isBusy(kernel) ? "still running" : "idle",
    detail: kernel.notebook, kernel,
  })), { canPickMany: true, title: "Stop which notebooks? Their variables and anything still running are lost." });
  if (!picked) return;
  await Promise.all(picked.map(({ kernel }) => call(kernel.server, `/api/kernels/${kernel.kernel}`, { method: "DELETE" })));
  // A server without kernels only wastes memory.
  for (const server of await runningServers()) {
    const left = await (await call(server, "/api/kernels")).json();
    if (!left.length) await call(server, "/api/shutdown", { method: "POST" });
  }
}

module.exports = { activate };

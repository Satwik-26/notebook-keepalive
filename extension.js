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
let storage, log;

async function activate(context) {
  storage = context.globalStorageUri.fsPath;
  fs.mkdirSync(storage, { recursive: true });
  log = vscode.window.createOutputChannel("Notebook Keepalive");

  const jupyter = await vscode.extensions.getExtension("ms-toolsai.jupyter").activate();
  const servers = jupyter.createJupyterServerCollection("keepalive", "Keep Running When VS Code Closes", {
    provideJupyterServers: () => [{ id: "local", label: "Keepalive (this computer)" }],
    resolveJupyterServer: async (server) => {
      const { url, token } = await ensureServer();
      return { ...server, connectionInformation: { baseUrl: vscode.Uri.parse(url), token } };
    },
  });
  context.subscriptions.push(log, servers,
    vscode.commands.registerCommand("notebookKeepalive.stopAll", stopAll));
  keepCaughtUp(context);
}

/**
 * Fills in output that arrived while VS Code was closed.
 * The Jupyter extension shows runs started in this window, so only older runs are ours to restore.
 */
async function keepCaughtUp(context) {
  let closed = false;
  context.subscriptions.push({ dispose: () => (closed = true) });
  const status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left);
  context.subscriptions.push(status);
  const shown = new Set(context.workspaceState.get("shownRuns", []));
  while (!closed) {
    try {
      const notebooks = (await Promise.all((await runningServers()).map(
        async (info) => (await call(info, "/keepalive/runs")).json()))).flat();
      const running = notebooks.filter(({ runs }) => runs.some((run) => !run.done)).length;
      status.text = `$(sync~spin) ${running} notebook${running === 1 ? "" : "s"} running in the background`;
      running ? status.show() : status.hide();
      for (const { notebook, runs } of notebooks) {
        const doc = vscode.workspace.notebookDocuments.find(
          (d) => notebook && d.uri.fsPath === vscode.Uri.file(notebook).fsPath);
        if (doc) await restore(doc, runs, shown);
      }
      // Remember finished runs, so output the user clears later stays cleared.
      await context.workspaceState.update("shownRuns", [...shown].slice(-1000));
    } catch (error) {
      log.appendLine(String(error.stack ?? error));
    }
    await sleep(2000);
  }
}

async function restore(doc, runs, shown) {
  const cells = doc.getCells();
  const matches = matchRuns(cells.map((cell) => cell.document.getText()), runs);
  for (const { index, run } of matches) {
    if (shown.has(run.id)) continue;
    if (run.done) shown.add(run.id);
    if (run.started > opened) continue;

    const cell = cells[index];
    const outputs = run.outputs.map(toVsCodeOutput);
    if (JSON.stringify(outputs.map(contents)) === JSON.stringify(cell.outputs.map(contents))) continue;

    const data = new vscode.NotebookCellData(cell.kind, cell.document.getText(), cell.document.languageId);
    data.metadata = { ...cell.metadata, execution_count: run.count };
    data.outputs = outputs;
    data.executionSummary = {
      executionOrder: run.count,
      ...(run.done && {
        success: !run.outputs.some((output) => output.output_type === "error"),
        timing: { startTime: run.started * 1000, endTime: run.ended * 1000 },
      }),
    };
    const edit = new vscode.WorkspaceEdit();
    edit.set(doc.uri, [vscode.NotebookEdit.replaceCells(new vscode.NotebookRange(index, index + 1), [data])]);
    await vscode.workspace.applyEdit(edit);
  }
}

const contents = (output) => output.items.map((item) => [item.mime, Buffer.from(item.data).toString("base64")]);

function toVsCodeOutput(output) {
  const { NotebookCellOutput: Output, NotebookCellOutputItem: Item } = vscode;
  const metadata = { outputType: output.output_type, metadata: output.metadata };
  if (output.output_type === "stream") return new Output([Item[output.name](output.text)], metadata);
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

/** One background server per Python and per version of us: an update must not reuse the old server. */
function infoFile(python) {
  const key = crypto.createHash("sha256").update(python + require("./package.json").version).digest("hex");
  return path.join(storage, `server-${key.slice(0, 12)}.json`);
}

async function call(info, route, options = {}) {
  const response = await fetch(info.url + route, {
    ...options, headers: { Authorization: `token ${info.token}` }, signal: AbortSignal.timeout(5000),
  });
  if (!response.ok) throw new Error(`${route}: ${response.status}`);
  return response;
}

async function readServer(file) {
  try {
    const info = JSON.parse(fs.readFileSync(file, "utf8"));
    await call(info, "/api/status");
    return info;
  } catch {
    return undefined; // never started, or gone since a reboot
  }
}

let starting;
const ensureServer = () => (starting ??= startServer().finally(() => (starting = undefined)));

async function startServer() {
  const python = await pythonPath();
  const file = infoFile(python);
  const alive = await readServer(file);
  if (alive) return alive;

  await ensurePackages(python);
  fs.rmSync(file, { force: true });
  const logPath = file.replace(/json$/, "log");
  const out = fs.openSync(logPath, "w");
  spawn(python, [path.join(__dirname, "keepalive_server.py"), file], {
    detached: true, stdio: ["ignore", out, out], windowsHide: true,
    env: { ...process.env, KEEPALIVE_TOKEN: crypto.randomBytes(24).toString("hex") },
  }).on("error", (error) => log.appendLine(String(error))).unref();
  fs.closeSync(out);

  for (let i = 0; i < 240; i++) {
    await sleep(250);
    const info = await readServer(file);
    if (info) return info;
  }
  throw new Error(`The background server did not start. Its log is at ${logPath}`);
}

async function ensurePackages(python) {
  const check = () => run(python, ["-c", "import jupyter_server, ipykernel"]);
  try {
    return await check();
  } catch {
    const choice = await vscode.window.showWarningMessage(
      `Notebook Keepalive needs jupyter_server and ipykernel in ${python}.`, { modal: true }, "Install");
    if (choice !== "Install") throw new vscode.CancellationError();
    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Notification, title: "Installing jupyter_server and ipykernel" },
      () => run(python, ["-m", "pip", "install", "jupyter_server", "ipykernel"]));
    await check();
  }
}

async function runningServers() {
  const files = fs.readdirSync(storage).filter((name) => /^server-\w+\.json$/.test(name));
  return (await Promise.all(files.map((name) => readServer(path.join(storage, name))))).filter(Boolean);
}

async function stopAll() {
  const servers = await runningServers();
  const choice = servers.length && await vscode.window.showWarningMessage(
    "Stop every background kernel? Anything still running is lost.", { modal: true }, "Stop");
  if (choice === "Stop") await Promise.all(servers.map((info) => call(info, "/api/shutdown", { method: "POST" })));
  if (!servers.length) vscode.window.showInformationMessage("No background kernels are running.");
}

module.exports = { activate };

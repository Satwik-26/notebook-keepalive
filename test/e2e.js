// Runs a notebook in a real VS Code, kills it mid-run, reopens it and checks nothing was missed.
// Run: npx @vscode/vsce package -o keepalive.vsix && node test/e2e.js
const assert = require("node:assert");
const { spawnSync, execSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { downloadAndUnzipVSCode, resolveCliArgsFromVSCodeExecutablePath } = require("@vscode/test-electron");
const { _electron } = require("playwright-core");

const home = path.resolve(".e2e");
const work = path.join(home, "work space"); // the space is on purpose
const file = path.join(work, "demo.ipynb");
const LINES = 40;
const cell = (source) => ({ cell_type: "code", metadata: {}, execution_count: null, outputs: [], source });
const notebook = {
  cells: [
    cell(`import time\nprint(open("data.csv").read(), flush=True)\nfor i in range(${LINES}):\n` +
      `    print("epoch", i, flush=True)\n    time.sleep(1)\n1 / 0`),
    cell("print('i is', i)"),
  ],
  metadata: { kernelspec: { name: "python3", display_name: "Python 3", language: "python" }, language_info: { name: "python" } },
  nbformat: 4, nbformat_minor: 5,
};
notebook.cells.forEach((c, i) => (c.id = `cell${i}`));

async function open(executable, name) {
  const app = await _electron.launch({
    executablePath: executable, timeout: 60000,
    args: [work, `--user-data-dir=${path.join(home, "data")}`, `--extensions-dir=${path.join(home, "ext")}`,
      "--no-sandbox", "--disable-gpu", "--disable-workspace-trust", "--skip-welcome", "--skip-release-notes", "--disable-updates"],
  });
  const page = await app.firstWindow();
  page.setDefaultTimeout(30000);
  await page.waitForTimeout(12000); // extensions
  if (!(await page.locator(".notebookOverlay").first().isVisible())) {
    await page.locator(".explorer-folders-view").getByText("demo.ipynb").first().dblclick();
  }
  await page.locator(".kernel-label").first().waitFor();
  const shot = (label) => page.screenshot({ path: path.join(home, `${name}-${label}.png`) });
  return { app, page, shot };
}

function kill(app) {
  const { pid } = app.process();
  if (process.platform === "win32") execSync(`taskkill /PID ${pid} /T /F`, { stdio: "ignore" });
  else process.kill(pid, "SIGKILL");
}

async function main() {
  fs.rmSync(home, { recursive: true, force: true });
  fs.mkdirSync(path.join(home, "data", "User"), { recursive: true });
  fs.mkdirSync(work);
  fs.writeFileSync(file, JSON.stringify(notebook));
  fs.writeFileSync(path.join(work, "data.csv"), "found the csv");
  const python = spawnSync("python", ["-c", "import sys; print(sys.executable)"], { encoding: "utf8" }).stdout.trim();
  fs.writeFileSync(path.join(home, "data", "User", "settings.json"), JSON.stringify({
    "python.defaultInterpreterPath": python, "workbench.startupEditor": "none", "chat.disableAIFeatures": true,
    "window.dialogStyle": "custom", "window.titleBarStyle": "custom",
  }));

  const executable = await downloadAndUnzipVSCode("stable");
  const [cli, ...cliArgs] = resolveCliArgsFromVSCodeExecutablePath(executable, { reuseMachineInstall: true });
  for (const extension of ["ms-python.python", "ms-toolsai.jupyter", path.resolve("keepalive.vsix")]) {
    const done = spawnSync(`"${cli}"`, [...cliArgs, `--user-data-dir="${path.join(home, "data")}"`,
      `--extensions-dir="${path.join(home, "ext")}"`, "--install-extension", `"${extension}"`, "--force"],
      { shell: true, encoding: "utf8" });
    console.log(done.stdout, done.stderr);
    assert.equal(done.status, 0);
  }

  let { app, page, shot } = await open(executable, "before");
  try {
    const rows = page.locator(".quick-input-list .monaco-list-row");
    await page.locator(".kernel-label").first().click();
    await page.waitForTimeout(3000);
    await shot("picker");
    const another = rows.filter({ hasText: "Select Another" }).first();
    if (await another.isVisible()) await another.click();
    await rows.filter({ hasText: "Keep Running" }).first().click();
    await page.waitForTimeout(8000); // first server start
    await shot("server");
    const python3 = rows.filter({ hasText: "Python 3" }).first();
    if (await python3.isVisible()) await python3.click();
    await page.waitForTimeout(2000);
    await page.locator(".notebookOverlay .monaco-editor").first().click();
    await page.keyboard.press("Control+Enter");
    await page.getByText("epoch 3").first().waitFor({ timeout: 60000 }).catch(() => {}); // output may be in a webview
    await page.waitForTimeout(12000);
    await shot("running");
  } finally {
    await shot("last").catch(() => {});
    kill(app);
  }
  console.log("VS Code killed");
  await new Promise((resolve) => setTimeout(resolve, 5000));

  ({ app, page, shot } = await open(executable, "after"));
  try {
    await shot("reopened");
    await page.waitForTimeout(LINES * 1000);
    await page.locator(".notebookOverlay .monaco-editor").first().click();
    await page.keyboard.press("Escape");
    await page.keyboard.press("ArrowDown");
    await page.waitForTimeout(500);
    await page.keyboard.press("Control+Enter");
    await page.waitForTimeout(5000);
    await page.keyboard.press("Control+S");
    await page.waitForTimeout(3000);
  } finally {
    await shot("last").catch(() => {});
    kill(app);
  }

  const [first, second] = JSON.parse(fs.readFileSync(file, "utf8")).cells;
  const text = (outputs) => outputs.flatMap((output) => output.text ?? []).join("");
  const epochs = Array.from({ length: LINES }, (_, i) => `epoch ${i}\n`).join("");
  assert.equal(text(first.outputs), "found the csv\n" + epochs);
  assert.equal(first.outputs.at(-1).ename, "ZeroDivisionError");
  assert.equal(text(second.outputs), `i is ${LINES - 1}\n`);
  console.log("Nothing was missed.");
}

main().then(() => process.exit(0), (error) => {
  console.error(error);
  process.exit(1);
});

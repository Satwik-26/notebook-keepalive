// Decides which cells missed output. No VS Code imports, so plain node can test it.

/** Pairs each cell with the latest recorded run of the same code. */
function matchRuns(cellCodes, runs) {
  const latest = new Map(runs.map((run) => [run.code, run])); // runs are oldest first
  return cellCodes.flatMap((code, index) => {
    // Two identical cells: we cannot tell which one ran, so leave both alone.
    const unique = cellCodes.indexOf(code) === cellCodes.lastIndexOf(code);
    return unique && latest.has(code) ? [{ index, run: latest.get(code) }] : [];
  });
}

/** Turns one saved notebook output into [mime, content] pairs. Buffers are binary, like plots. */
function outputItems(output) {
  const text = (value) => (Array.isArray(value) ? value.join("") : value);
  return Object.entries(output.data).map(([mime, value]) => {
    if (/^image\/(?!svg)|^application\/pdf$/.test(mime)) return [mime, Buffer.from(text(value), "base64")];
    if (/[/+]json$/.test(mime) && typeof value !== "string") return [mime, Buffer.from(JSON.stringify(value))];
    return [mime, Buffer.from(text(value))];
  });
}

module.exports = { matchRuns, outputItems };

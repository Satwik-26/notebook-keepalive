const test = require("node:test");
const assert = require("node:assert");
const { matchRuns, outputItems } = require("../catchup");

test("a cell gets its latest run", () => {
  const runs = [{ id: 1, code: "a" }, { id: 2, code: "b" }, { id: 3, code: "a" }];
  assert.deepEqual(matchRuns(["a", "never run"], runs), [{ index: 0, run: runs[2] }]);
});

test("an edited cell and twin cells are left alone", () => {
  const runs = [{ id: 1, code: "a" }];
  assert.deepEqual(matchRuns(["a + 1"], runs), []);
  assert.deepEqual(matchRuns(["a", "a"], runs), []);
});

test("plots become bytes, text stays text", () => {
  const items = outputItems({ data: { "image/png": "aGk=", "text/plain": ["x", "y"], "application/json": { a: 1 } } });
  assert.deepEqual(items.map(([mime, data]) => [mime, data.toString()]),
    [["image/png", "hi"], ["text/plain", "xy"], ["application/json", '{"a":1}']]);
});

import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import test from "node:test";
import ts from "typescript";

const source = ts.transpileModule(fs.readFileSync(new URL("../src/librarySync.ts", import.meta.url), "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;

function load(fetch) {
  const events = [], exports = {};
  vm.runInNewContext(source, {
    exports, require: () => ({ API_BASE: "http://test" }), fetch, URLSearchParams,
    Event: class { constructor(type) { this.type = type; } },
    window: { dispatchEvent: (event) => events.push(event.type) },
    setTimeout: (callback) => setImmediate(callback),
  });
  return { api: exports, events };
}
const response = (data, ok = true) => ({ ok, status: ok ? 200 : 503, json: async () => data });

test("startup, resume and manual requests share a single active scan", async () => {
  let release, calls = 0;
  const pending = new Promise((resolve) => { release = resolve; });
  const { api, events } = load(async () => { calls++; await pending; return response({ pending: false }); });
  const first = api.requestLibraryScan();
  assert.equal(api.requestLibraryScan(), first);
  assert.equal(api.requestLibraryScan(), first);
  release();
  await first;
  assert.equal(calls, 1);
  assert.equal(api.libraryScanState().running, false);
  assert.equal(events.filter((name) => name === "library-updated").length, 1);
});

test("connection failure retries; partial success only retries unfinished folders", async () => {
  const urls = [];
  const { api } = load(async (url) => {
    urls.push(url);
    if (urls.length === 1) return response({ detail: "offline" }, false);
    if (urls.length === 2) return response({ pending: true, retry_folders: ["Anime A"] });
    return response({ pending: false });
  });
  await api.requestLibraryScan();
  assert.equal(urls.length, 3);
  assert.equal(urls[0], "http://test/library/scan");
  assert.equal(urls[1], "http://test/library/scan");
  assert.equal(new URL(urls[2]).searchParams.get("folder"), "Anime A");
});

test("after completion there is no periodic scan; the next explicit trigger can run", async () => {
  let calls = 0;
  const { api } = load(async () => { calls++; return response({ pending: false }); });
  await api.requestLibraryScan();
  await new Promise(setImmediate);
  assert.equal(calls, 1);
  await api.requestLibraryScan();
  assert.equal(calls, 2);
});

test("resume during an old scan schedules exactly one fresh full reconciliation", async () => {
  let release, calls = 0;
  const pending = new Promise((resolve) => { release = resolve; });
  const { api } = load(async () => {
    calls++;
    if (calls === 1) await pending;
    return response({ pending: false });
  });
  const first = api.requestLibraryScan();
  assert.equal(api.requestLibraryScan(true), first);
  assert.equal(api.requestLibraryScan(true), first);
  release();
  await first;
  assert.equal(calls, 2);
});

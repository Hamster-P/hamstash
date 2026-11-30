import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import test from "node:test";
import ts from "typescript";

const source = ts.transpileModule(fs.readFileSync(new URL("../src/librarySync.ts", import.meta.url), "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;

function load(fetch, timers = {
  setTimeout: (callback) => setImmediate(callback),
  clearTimeout: (timer) => clearImmediate(timer),
}) {
  const events = [], exports = {};
  vm.runInNewContext(source, {
    exports, require: () => ({ API_BASE: "http://test" }), fetch, URLSearchParams,
    Event: class { constructor(type) { this.type = type; } },
    window: { dispatchEvent: (event) => events.push(event.type) },
    ...timers,
  });
  return { api: exports, events };
}
const response = (data, ok = true, status = ok ? 200 : 503) => ({ ok, status, json: async () => data });
const failingBody = (error) => ({ ok: true, status: 200, json: async () => { throw error; } });

// 超过 limit 次还在请求就让它成功，避免无限重试把测试挂住。
async function run(reply, limit = 30) {
  let calls = 0;
  const { api } = load(async () => (++calls > limit ? response({ pending: false }) : reply(calls)));
  await api.requestLibraryScan();
  return { calls, state: api.libraryScanState() };
}

test("a rejected request or version mismatch stops immediately", async () => {
  for (const [reply, message] of [
    [() => response({ detail: "参数错误" }, false, 400), /参数错误.*已停止自动重试/],
    [() => response({ detail: "Not Found" }, false, 404), /Not Found.*已停止自动重试/],
    [() => response({ status: "success" }), /版本不匹配.*已停止自动重试/],
    [() => failingBody(Object.assign(new Error("bad json"), { name: "SyntaxError" })), /版本不匹配.*已停止自动重试/],
  ]) {
    const { calls, state } = await run(reply);
    assert.equal(calls, 1);
    assert.equal(state.running, false);
    assert.match(state.message, message);
  }
});

test("persistent server errors stop after the retry limit", async () => {
  const { calls, state } = await run(() => response({ detail: "媒体库对账出错" }, false, 500));
  assert.equal(calls, 9);
  assert.equal(state.running, false);
  assert.match(state.message, /媒体库对账出错.*已停止自动重试/);
});

test("a successful response resets the server error count", async () => {
  const { calls, state } = await run((call) => call % 6 === 0
    ? response({ pending: true, busy: true, retry_folders: [] })
    : response({}, false, 500));
  assert.equal(calls, 31);
  assert.equal(state.message, "");
});

test("offline and unavailable library keep waiting", async () => {
  for (const reply of [
    () => { throw new TypeError("Failed to fetch"); },
    () => response({ detail: "媒体库当前无法访问" }, false, 503),
    () => failingBody(new TypeError("connection lost while reading")),
  ]) {
    const { calls, state } = await run(reply);
    assert.equal(calls, 31);
    assert.equal(state.message, "");
  }
});

test("a manual refresh during a failing request still restarts", async () => {
  let calls = 0;
  const { api } = load(async () => {
    if (++calls === 1) {
      await null; // 请求已经发出、还没返回时点击刷新
      api.requestLibraryScan(true);
      return response({}, false, 400);
    }
    return response({ pending: false });
  });
  await api.requestLibraryScan();
  assert.equal(calls, 2);
  assert.equal(api.libraryScanState().message, "");
});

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

test("a permanently unreadable folder stops retrying and keeps an explanation", async () => {
  let calls = 0;
  const { api } = load(async () => { calls++; return response({ pending: true, retry_folders: ["Locked"] }); });
  await api.requestLibraryScan();
  assert.equal(calls, 9);
  assert.equal(api.libraryScanState().running, false);
  assert.match(api.libraryScanState().message, /已停止自动重试/);
});

test("waiting for file organizing never counts toward giving up", async () => {
  let calls = 0;
  const { api } = load(async () => {
    calls++;
    return response(calls <= 20 ? { pending: true, busy: true, retry_folders: ["Anime A"] } : { pending: false });
  });
  await api.requestLibraryScan();
  assert.equal(calls, 21);
  assert.equal(api.libraryScanState().message, "");
});

test("manual refresh interrupts the retry wait", async () => {
  const urls = [];
  let sleeping;
  const waiting = new Promise((resolve) => { sleeping = resolve; });
  const { api } = load(async (url) => {
    urls.push(url);
    return response(urls.length === 1 ? { pending: true, retry_folders: ["Anime A"] } : { pending: false });
  }, { setTimeout: () => { sleeping(); return 1; }, clearTimeout: () => {} }); // 定时器永远不触发
  const first = api.requestLibraryScan();
  await waiting;
  api.requestLibraryScan(true);
  await first;
  assert.deepEqual(urls, ["http://test/library/scan", "http://test/library/scan"]);
});

test("an oversized retry list falls back to a full scan", async () => {
  const urls = [];
  const folders = Array.from({ length: 600 }, (_, i) => `葬送的芙莉莲 [bgm-${i}]`);
  const { api } = load(async (url) => {
    urls.push(url);
    return response(urls.length === 1 ? { pending: true, retry_folders: folders } : { pending: false });
  });
  await api.requestLibraryScan();
  assert.deepEqual(urls, ["http://test/library/scan", "http://test/library/scan"]);
});

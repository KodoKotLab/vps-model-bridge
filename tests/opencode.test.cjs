// node --experimental-vm-modules --test tests/opencode.test.cjs
// Run the actual plugin modules with fake Windows, network and OpenCode services.
const assert = require("node:assert/strict");
const { randomUUID } = require("node:crypto");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.join(__dirname, "..", "opencode", "plugins");
const sample = "https://gateway.example.invalid/api/v1";
const base = "https://gateway.test/api/v1";
const fixture = randomUUID();
const now = 1800000000;
const read = name => readFileSync(path.join(root, name), "utf8");

async function load(name, { url = base, fetch, key, execFile } = {}) {
  const context = vm.createContext({
    URL, AbortSignal, fetch,
    Date: { now: () => now * 1000 },
    process: { platform: "win32", env: { SystemRoot: "X:\\Windows", CLAUDE_VPS_API_KEY: key } },
  });
  const mod = new vm.SourceTextModule(read(name).replace(sample, url), { context });
  await mod.link(name => {
    const stubs = { "node:path": { win32: path.win32 }, "node:child_process": { execFile } };
    const entries = Object.entries(stubs[name]);
    return new vm.SyntheticModule(Object.keys(stubs[name]), function () {
      for (const [k, v] of entries) this.setExport(k, v);
    }, { context });
  });
  await mod.evaluate();
  return mod.namespace.default;
}

test("Windows fallback only supplies missing authorization at the pinned endpoint", async () => {
  let runs = 0, hook;
  const plugin = await load("claude-vps-windows.js", {
    execFile(file, args, options, done) {
      runs++;
      assert.equal(file, "X:\\Windows\\System32\\reg.exe");
      assert.deepEqual([...args], ["query", "HKCU\\Environment", "/v", "CLAUDE_VPS_API_KEY"]);
      assert.equal(options.windowsHide, true);
      done(null, "   CLAUDE_VPS_API_KEY    REG_SZ    " + fixture + "\r\n");
    },
  });
  await plugin.setup({ session: { hook: async (name, fn, filter) => {
    assert.equal(name, "http.request");
    assert.equal(filter.providerID, "claude-vps");
    hook = fn;
  } } });
  const endpoint = base + "/chat/completions";
  async function send(url, providerID = "claude-vps", method = "POST", existing = null) {
    const headers = new Headers();
    if (existing) headers.set("Authorization", existing);
    await hook({ model: { providerID }, request: { url, method, headers } });
    return headers.get("Authorization");
  }
  for (const other of [base + "/usage", endpoint + "?x", endpoint.replace("https:", "http:"),
                       endpoint.replace(".test/", ".test.example/"), endpoint.replace(".test/", ".test:8443/")])
    assert.equal(await send(other), null);
  assert.equal(await send(endpoint, "another"), null);
  assert.equal(await send(endpoint, "claude-vps", "GET"), null);
  assert.equal(await send(endpoint, "claude-vps", "POST", "manual"), "manual");
  assert.equal(runs, 0);
  assert.equal(await send(endpoint), "Bearer " + fixture);
  assert.equal(runs, 1);
});

async function usage(options) {
  const plugin = await load("claude-vps-limits/index.js", options);
  let fn;
  await plugin.setup({ rpc: { register: async (def, handlers) => {
    assert.equal(def.id, "claude-vps-limits");
    assert.equal(def.methods.usage.input.additionalProperties, false);
    fn = handlers.usage;
  } } });
  return fn;
}

test("unconfigured templates do not access a key or the network", async () => {
  let calls = 0;
  const options = { url: sample, key: fixture, fetch: () => calls++, execFile: () => calls++ };
  const plugin = await load("claude-vps-windows.js", options);
  await plugin.setup({ session: { hook: () => calls++ } });
  const readUsage = await usage(options);
  assert.equal((await readUsage()).state, "invalid");
  assert.equal(calls, 0);
});

test("usage coalesces requests, filters extra fields and preserves real zero", async () => {
  let calls = 0;
  const fn = await usage({
    key: fixture,
    async fetch(url, opts) {
      calls++;
      assert.equal(url, base + "/usage");
      assert.equal(opts.redirect, "error");
      assert.equal(opts.headers.Authorization, "Bearer " + fixture);
      return Response.json({
        updated_at: now, private_field: fixture,
        five_hour: { used_percentage: 12.5, resets_at: now + 60 },
        seven_day: { used_percentage: 100 },
      });
    },
  });
  const [a, b] = await Promise.all([fn(), fn()]);
  assert.deepEqual({ ...a }, { state: "ok", updated: now, five: 87.5, fiveReset: now + 60, week: 0 });
  assert.equal(a, b);
  assert.equal(await fn(), a);
  assert.equal(calls, 1);
});

test("expired, malformed and inaccessible windows do not become 100% remaining", async () => {
  for (const five_hour of [{ used_percentage: 1, resets_at: now }, { used_percentage: 110 },
                           { used_percentage: null }, { used_percentage: "0" }, null]) {
    const fn = await usage({ key: fixture, fetch: () => Response.json({ five_hour }) });
    assert.deepEqual({ ...await fn() }, { state: "ok" });
  }
  for (const [status, state] of [[401, "auth"], [403, "auth"], [502, "offline"]]) {
    const fn = await usage({ key: fixture, fetch: () => new Response(fixture, { status }) });
    assert.deepEqual({ ...await fn() }, { state });
  }
});

test("only the local Claude composer displays the counters, details and stale state", async () => {
  let active = true, local = true, slot, popup, queued, tick, time = now, requests = 0;
  const listeners = [];
  const signal = { Connect(fn) { listeners.push(fn); return { Disconnect() {} }; } };
  const services = {
    Composer: { Model: () => ({ providerId: active ? "claude-vps" : "other" }),
                Directory: () => "project", FocusChanged: signal },
    System: { Now: () => time * 1000 },
    Server: { IsLocal: () => local, Connected: signal, OnEvent: () => signal,
      async RpcAsync(id, method, _, opts) {
        requests++;
        assert.equal(id, "claude-vps-limits");
        assert.equal(method, "usage");
        assert.equal(opts.server, "local");
        return {ok: true, json: {output: {state: "ok", five: 81, fiveReset: now + 30, week: 0, updated: now}}};
      } },
    Popover: { Toggle() {} },
  };
  const node = (props, children) => ({ props, children });
  const ui = { row: node, col: node, button: node, progressBar: node, text: (text, props) => ({ text, props }) };
  const sandbox = {
    module: {}, require: name => name === "@opencode/ui" ? ui : { defineWindow: f => f },
    task: { spawn(fn) { queued = fn(); }, defer(fn) { fn(); } },
    setInterval(fn) { tick = fn; }, clearInterval() {},
  };
  vm.runInNewContext(read("claude-vps-limits/init.js"), sandbox);
  const cleanup = sandbox.module.exports({
    GetService: name => services[name], FocusChanged: signal,
    CreateSignal: () => ({ Fire() {}, Version: () => time }),
    AddSlot(s) { slot = s; }, AddPopover(p) { popup = p; },
  });
  const view = { Handler: f => f, Memo: (_, __, f) => f() };
  const render = () => slot.render(view, {});
  await queued;
  assert.equal(slot.at, "composer.toolbar");
  assert.match(render().props.label, /81%.*0%/);
  assert.match(JSON.stringify(popup.render(view)), /МСК/);
  active = false;
  time += 960;
  tick();
  assert.equal(render(), null);
  active = true;
  local = false;
  tick();
  assert.equal(render(), null);
  assert.equal(requests, 1);
  local = true;
  listeners[0](true);
  await queued;
  assert.equal(requests, 2);
  assert.match(render().props.label, /—.*0%.*Устаревшие/);
  cleanup();
});

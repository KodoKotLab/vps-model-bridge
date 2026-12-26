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

async function load(name, { url = base, fetch, key, execFile, clock = () => now * 1000 } = {}) {
  const context = vm.createContext({
    URL, AbortSignal, TextDecoder, fetch,
    Date: { now: clock },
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
    assert.ok(def.methods.usage.output.properties.state.enum.includes("invalid_key"));
    fn = handlers.usage;
  } } });
  return fn;
}

test("both registry fallbacks accept literal strings without expanding variable references", async () => {
  for (const [type, value, state] of [
    ["REG_SZ", fixture, "ok"], ["REG_EXPAND_SZ", fixture, "ok"],
    ["REG_EXPAND_SZ", "%OTHER_VARIABLE%", "missing"], ["REG_EXPAND_SZ", fixture + "%FOO%", "missing"],
    ["REG_DWORD", "123", "missing"], ["REG_SZ", "two words", "invalid_key"],
  ]) {
    const valid = state === "ok";
    let hook, calls = 0;
    const options = {
      execFile(file, args, opts, done) {
        done(null, "HKEY_CURRENT_USER\\Environment\r\n    CLAUDE_VPS_API_KEY    " + type + "    " + value + "\r\n");
      },
      async fetch(url, opts) {
        calls++;
        assert.equal(opts.headers.Authorization, "Bearer " + fixture);
        return Response.json({ five_hour: { used_percentage: 1 } });
      },
    };
    const auth = await load("claude-vps-windows.js", options);
    await auth.setup({ session: { hook: async (_, fn) => { hook = fn; } } });
    const request = { url: base + "/chat/completions", method: "POST", headers: new Headers() };
    await hook({ model: { providerID: "claude-vps" }, request });
    assert.equal(request.headers.get("authorization"), valid ? "Bearer " + fixture : null);
    const readUsage = await usage(options);
    assert.equal((await readUsage()).state, state);
    assert.equal(calls, valid ? 1 : 0);
  }
});

test("registry parsing preserves whitespace in the value and rejects extra lines", async () => {
  for (const type of ["REG_SZ", "REG_EXPAND_SZ"]) {
    for (const value of [" " + fixture, fixture + " ", "\t" + fixture, fixture + "\t",
                         "bad value " + fixture, fixture + "\r\nmore", fixture + "\n",
                         fixture + "\r\n", fixture + "\r", fixture + "\r\n\r\n", "\n" + fixture]) {
      let hook, calls = 0;
      const options = {
        execFile(file, args, opts, done) {
          done(null, "\r\nHKEY_CURRENT_USER\\Environment\r\n    CLAUDE_VPS_API_KEY    " +
            type + "    " + value + "\r\n\r\n");
        },
        fetch() { calls++; return Response.json({}); },
      };
      const auth = await load("claude-vps-windows.js", options);
      await auth.setup({ session: { hook: async (_, fn) => { hook = fn; } } });
      const request = { url: base + "/chat/completions", method: "POST", headers: new Headers() };
      await hook({ model: { providerID: "claude-vps" }, request });
      assert.equal(request.headers.has("authorization"), false);
      const readUsage = await usage(options);
      assert.equal((await readUsage()).state, /[\r\n]/.test(value) ? "missing" : "invalid_key");
      assert.equal(calls, 0);
    }
  }
});

test("registry keys below the gateway minimum never become an authorization header", async () => {
  for (const type of ["REG_SZ", "REG_EXPAND_SZ"]) {
    for (const length of [1, 31, 32, 36]) {
      const key = fixture.slice(0, length);
      const valid = length >= 32;
      let hook, calls = 0;
      const options = {
        execFile(file, args, opts, done) {
          done(null, "\r\nHKEY_CURRENT_USER\\Environment\r\n    CLAUDE_VPS_API_KEY    " +
            type + "    " + key + "\r\n\r\n");
        },
        async fetch(url, opts) {
          calls++;
          assert.equal(opts.headers.Authorization, "Bearer " + key);
          return Response.json({ five_hour: { used_percentage: 0 } });
        },
      };
      const auth = await load("claude-vps-windows.js", options);
      await auth.setup({ session: { hook: async (_, fn) => { hook = fn; } } });
      const request = { url: base + "/chat/completions", method: "POST", headers: new Headers() };
      await hook({ model: { providerID: "claude-vps" }, request });
      assert.equal(request.headers.get("authorization"), valid ? "Bearer " + key : null);
      const readUsage = await usage(options);
      const result = await readUsage();
      assert.equal(result.state, valid ? "ok" : "invalid_key");
      assert.equal(calls, valid ? 1 : 0);
      if (!valid) assert.deepEqual(Object.keys(result).sort(), ["cacheUntilMs", "startedAtMs", "state"]);
    }
  }
});

test("invalid environment keys stay local and the indicator explains the minimum", async () => {
  for (const key of [fixture.slice(0, 31), fixture + " ", " " + fixture, fixture + "\t",
                     "\t" + fixture, fixture + "\n", fixture + "\r\n", "é".repeat(32)]) {
    let calls = 0;
    const readUsage = await usage({
      key,
      execFile(file, args, opts, done) { calls++; done(null, ""); },
      fetch() { calls++; return Response.json({}); },
    });
    const w = mountWindow(null, readUsage);
    await w.done();
    assert.equal(calls, 0);
    assert.deepEqual({ ...await readUsage() }, {
      state: "invalid_key", startedAtMs: now * 1000, cacheUntilMs: now * 1000 + 5000,
    });
    const details = JSON.stringify(w.popup.render(w.view));
    assert.match(JSON.stringify(w.render()), /Проверьте ключ/);
    assert.match(w.render().props.label, /32/);
    assert.match(w.render().props.help, /32/);
    assert.match(details, /32.*ASCII.*пробел/);
    assert.match(details, /перезапустите OpenCode/);
    assert.doesNotMatch(details, /Ожидаем данные/);
    assert.ok(!details.includes(key) && !JSON.stringify(w.render()).includes(key));
    w.cleanup();
  }
});

test("the indicator recovers after a registry key is corrected", async () => {
  let time = now, length = 32, calls = 0;
  const readUsage = await usage({
    clock: () => time * 1000,
    execFile(file, args, opts, done) {
      done(null, "    CLAUDE_VPS_API_KEY    REG_SZ    " + fixture.slice(0, length) + "\r\n");
    },
    async fetch() {
      calls++;
      return Response.json({ updated_at: time, five_hour: { used_percentage: 10 * calls } });
    },
  });
  const w = mountWindow(null, readUsage, time);
  await w.done();
  assert.match(w.render().props.label, /90%/);
  for (const size of [31, 32]) {
    length = size;
    time += 61;
    w.state.time = time;
    w.tick();
    await w.done();
    const label = w.render().props.label;
    assert.doesNotMatch(label, /90%/);
    assert.match(label, size === 31 ? /32/ : /80%/);
  }
  assert.equal(calls, 2);
  w.cleanup();
});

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
  assert.deepEqual({ ...a }, { state: "ok", updated: now, five: 87.5, fiveReset: now + 60, week: 0,
    startedAtMs: now * 1000, cacheUntilMs: now * 1000 + 5000 });
  assert.equal(a, b);
  assert.equal(await fn(), a);
  assert.equal(calls, 1);
});

test("expired, malformed and inaccessible windows do not become 100% remaining", async () => {
  for (const five_hour of [{ used_percentage: 1, resets_at: now }, { used_percentage: 110 },
                           { used_percentage: null }, { used_percentage: "0" }, null]) {
    const fn = await usage({ key: fixture, fetch: () => Response.json({ five_hour }) });
    assert.deepEqual({ ...await fn() }, { state: "ok", startedAtMs: now * 1000, cacheUntilMs: now * 1000 + 5000 });
  }
  for (const [status, state] of [[401, "auth"], [403, "auth"], [502, "offline"]]) {
    const fn = await usage({ key: fixture, fetch: () => new Response(fixture, { status }) });
    assert.deepEqual({ ...await fn() }, { state, startedAtMs: now * 1000, cacheUntilMs: now * 1000 + 5000 });
  }
});

test("usage accepts exactly 64 KiB and stops oversized streams regardless of Content-Length", async () => {
  const json = Buffer.from(JSON.stringify({ five_hour: { used_percentage: 1 }, note: "Пример" }));
  const full = Buffer.concat([json, Buffer.alloc(65536 - json.length, 32)]);
  const split = full.indexOf("П") + 1; // Split a multibyte character.
  const exact = await usage({ key: fixture, fetch: () => new Response(new ReadableStream({
    start(c) { c.enqueue(full.subarray(0, split)); c.enqueue(full.subarray(split)); c.close(); },
  })) });
  assert.equal((await exact()).five, 99);
  for (const size of [undefined, "100", "65537"]) {
    let cancelled = false;
    const stream = new ReadableStream({
      start(c) { c.enqueue(full); c.enqueue(Buffer.from(" ")); },
      pull(c) { c.close(); }, // A reader that ignores the limit will reach EOF.
      cancel() { cancelled = true; },
    }, { highWaterMark: 0 });
    const headers = size ? { "content-length": size } : {};
    const fn = await usage({ key: fixture, fetch: () => new Response(stream, { headers }) });
    assert.equal((await fn()).state, "invalid");
    assert.equal(cancelled, true);
  }
});

test("usage rejects an empty body, malformed JSON and invalid UTF-8", async () => {
  for (const body of [null, "{", Buffer.from([0xff])]) {
    const fn = await usage({ key: fixture, fetch: () => new Response(body) });
    assert.equal((await fn()).state, "invalid");
  }
});

function mountWindow(firstRequest, readUsage, time = now) {
  const state = { active: true, local: true, time, requests: 0 };
  let slot, popup, queued, tick;
  const listeners = [];
  const signal = { Connect(fn) { listeners.push(fn); return { Disconnect() {} }; } };
  const services = {
    Composer: { Model: () => ({ providerId: state.active ? "claude-vps" : "other" }),
                Directory: () => "project", FocusChanged: signal },
    System: { Now: () => state.time * 1000 },
    Server: { IsLocal: () => state.local, Connected: signal,
      OnEvent(name) {
        assert.equal(name, "session.idle");
        return { Connect(fn) { state.idle = fn; return { Disconnect() {} }; } };
      },
      async RpcAsync(id, method, _, opts) {
        state.requests++;
        assert.equal(id, "claude-vps-limits");
        assert.equal(method, "usage");
        assert.equal(opts.server, "local");
        if (state.requests === 1 && firstRequest) await firstRequest;
        if (readUsage) return { ok: true, json: { output: await readUsage() } };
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
    CreateSignal: () => ({ Fire() {}, Version: () => state.time }),
    AddSlot(s) { slot = s; }, AddPopover(p) { popup = p; },
  });
  const view = { Handler: f => f, Memo: (_, __, f) => f() };
  const render = () => slot.render(view, {});
  return { state, slot, popup, view, render, tick, cleanup, focus: listeners[0], done: () => queued };
}

test("only the local Claude composer displays the counters, details and stale state", async () => {
  const { state, slot, popup, view, render, tick, cleanup, focus, done } = mountWindow();
  await done();
  assert.equal(slot.at, "composer.toolbar");
  assert.match(render().props.label, /81%.*0%/);
  assert.match(JSON.stringify(popup.render(view)), /МСК/);
  state.active = false;
  state.time += 960;
  tick();
  assert.equal(render(), null);
  state.active = true;
  state.local = false;
  tick();
  assert.equal(render(), null);
  assert.equal(state.requests, 1);
  state.local = true;
  focus(true);
  await done();
  assert.equal(state.requests, 2);
  assert.match(render().props.label, /—.*0%.*Устаревшие/);
  cleanup();
});

test("session.idle survives a pending RPC and waits for the five-second cache", async () => {
  const first = Promise.withResolvers();
  const { state, tick, done, cleanup } = mountWindow(first.promise);
  state.time += 1;
  state.idle();
  state.time += 1;
  first.resolve();
  await done();
  for (const elapsed of [4, 6, 8, 10]) {
    state.time = now + elapsed;
    tick();
    await done();
    assert.equal(state.requests, elapsed < 7 ? 1 : 2);
  }
  // A separate short turn may also finish while the previous sample is cached.
  state.idle();
  state.time += 2;
  tick();
  await done();
  assert.equal(state.requests, 2);
  state.time += 2;
  tick();
  await done();
  assert.equal(state.requests, 3);
  cleanup();
});

test("switching away and back suspends the pending refresh until the cache expires", async () => {
  const { state, tick, done, cleanup } = mountWindow();
  await done();
  state.time += 0.25;
  state.idle();
  state.active = false;
  state.time = now + 2;
  tick();
  assert.equal(state.requests, 1);
  state.active = true;
  state.time = now + 4;
  tick();
  await done();
  assert.equal(state.requests, 1);
  state.time = now + 6;
  tick();
  await done();
  assert.equal(state.requests, 2);
  state.time += 2;
  tick();
  await done();
  assert.equal(state.requests, 2);
  cleanup();
});

test("two windows refresh after a shared cache hit from before session.idle", async () => {
  let time = now, used = 10, calls = 0;
  const get = await usage({ key: fixture, clock: () => time * 1000, fetch: async () => {
    calls++;
    return Response.json({ updated_at: time, five_hour: { used_percentage: used } });
  } });
  const a = mountWindow(null, get, time);
  await a.done();
  time += 10;
  const b = mountWindow(null, get, time);
  await b.done();
  assert.equal(calls, 2);
  used = 30;
  time++;
  for (const w of [a, b]) {
    w.state.time = time;
    w.state.idle();
  }
  for (const offset of [12, 14, 16, 18, 20]) {
    time = now + offset;
    for (const w of [a, b]) {
      w.state.time = time;
      w.tick();
    }
    await Promise.all([a.done(), b.done()]);
  }
  assert.equal(calls, 3);
  for (const w of [a, b]) {
    assert.match(w.render().props.label, /70%/);
    w.cleanup();
  }
});

test("a local turn ending while another provider is selected is checked on return", async () => {
  const { state, tick, done, cleanup, focus } = mountWindow();
  await done();
  state.time += 2;
  tick();
  state.active = false;
  state.time += 0.5;
  state.idle();
  assert.equal(state.requests, 1);
  state.time += 0.5;
  state.active = true;
  focus(true);
  for (const offset of [4, 6, 8]) {
    state.time = now + offset;
    tick();
    await done();
  }
  assert.equal(state.requests, 2);
  state.active = false;
  state.idle();
  state.time += 20;
  tick();
  assert.equal(state.requests, 2);
  cleanup();
});

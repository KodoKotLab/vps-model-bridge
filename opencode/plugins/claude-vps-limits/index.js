// VPS Model Bridge usage. The window receives only a status and normalized numbers.
import { execFile } from "node:child_process";
import { win32 } from "node:path";

const id = "claude-vps-limits";
const maxUsageBytes = 65536;
const cacheMs = 5000;
const endpoint = "https://gateway.example.invalid/api/v1/usage";
const percent = { type: "number", minimum: 0, maximum: 100 };
const timestamp = { type: "integer", minimum: 1, maximum: 253402289000 };
const milliseconds = { type: "integer", minimum: 0, maximum: Number.MAX_SAFE_INTEGER };
const methods = {
  usage: {
    input: { type: "object", additionalProperties: false },
    output: {
      type: "object", required: ["state"], additionalProperties: false,
      properties: {
        state: { type: "string", enum: ["ok", "missing", "invalid_key", "auth", "offline", "invalid"] },
        startedAtMs: milliseconds, cacheUntilMs: milliseconds,
        updated: timestamp, five: percent, week: percent,
        fiveReset: timestamp, weekReset: timestamp,
      },
    },
  },
};

function registryKey(output) {
  // Remove only the final line ending and the matching blank lines around
  // a formatted reg.exe result. Any extra row belongs to the value.
  const rows = output.split(/\r?\n/);
  if (rows.pop() !== "") return;
  if (rows[0] === "") {
    rows.shift();
    if (rows.pop() !== "") return;
  }
  if (rows.length === 2 && /^HKEY_CURRENT_USER\\Environment$/i.test(rows[0])) rows.shift();
  if (rows.length !== 1) return;
  // Keep the separators on both sides of the type identical, preserving spaces in the key.
  const match = /^[ \t]*CLAUDE_VPS_API_KEY([ \t]+)(REG_SZ|REG_EXPAND_SZ)\1(.+)$/i.exec(rows[0]);
  if (!match) return;
  const [, , type, key] = match;
  // Only literal keys. Never resolve references to other environment variables.
  if (type.toUpperCase() === "REG_EXPAND_SZ" && /%[^%]+%/.test(key)) return;
  return key;
}

function credential() {
  const key = process.env.CLAUDE_VPS_API_KEY;
  if (key) return key;
  // A Windows updater can start the service without the user environment.
  const root = process.env.SystemRoot || process.env.SYSTEMROOT;
  if (process.platform !== "win32" || !root || !win32.isAbsolute(root)) return;
  const system32 = win32.join(root, "System32");
  return new Promise(resolve => {
    execFile(win32.join(system32, "reg.exe"),
      ["query", "HKCU\\Environment", "/v", "CLAUDE_VPS_API_KEY"],
      { cwd: system32, encoding: "utf8", windowsHide: true, timeout: 3000, maxBuffer: 16384 },
      (err, output) => resolve(err ? undefined : registryKey(output)));
  });
}

function validTime(t) {
  return Number.isInteger(t) && t > 0 && t <= 253402289000;
}

function normalize(data, now) {
  if (!data || typeof data !== "object" || !("five_hour" in data || "seven_day" in data))
    return { state: "invalid" };
  const out = { state: "ok" };
  if (validTime(data.updated_at)) out.updated = data.updated_at;
  for (const [source, target] of [["five_hour", "five"], ["seven_day", "week"]]) {
    const item = data[source];
    const used = item?.used_percentage;
    if (!Number.isFinite(used) || used < 0 || used > 100) continue;
    if (item.resets_at != null) {
      if (!validTime(item.resets_at) || item.resets_at <= now) continue;
      out[target + "Reset"] = item.resets_at;
    }
    out[target] = Math.round((100 - used) * 100) / 100;
  }
  return out;
}

async function readUsage(res) {
  if (!res.body) return { state: "invalid" };
  if (Number(res.headers.get("content-length")) > maxUsageBytes) {
    await res.body.cancel();
    return { state: "invalid" };
  }
  // Bound the bytes delivered by fetch, including chunked and decompressed bodies.
  const bytes = new Uint8Array(maxUsageBytes);
  const reader = res.body.getReader();
  let length = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (length + value.byteLength > maxUsageBytes) {
        await reader.cancel();
        return { state: "invalid" };
      }
      bytes.set(value, length);
      length += value.byteLength;
    }
  } finally {
    reader.releaseLock();
  }
  try {
    const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes.subarray(0, length));
    return normalize(JSON.parse(text), Date.now() / 1000);
  } catch {
    return { state: "invalid" };
  }
}

async function download() {
  try {
    if (new URL(endpoint).hostname.endsWith(".invalid")) return { state: "invalid" };
    const key = await credential();
    if (!key) return { state: "missing" };
    if (key.length < 32 || /[^!-~]/.test(key)) return { state: "invalid_key" };
    const res = await fetch(endpoint, {
      method: "GET", redirect: "error", cache: "no-store",
      headers: { Accept: "application/json", Authorization: "Bearer " + key },
      signal: AbortSignal.timeout(8000),
    });
    if (!res.ok) {
      await res.body?.cancel();
      return { state: res.status === 401 || res.status === 403 ? "auth" : "offline" };
    }
    return await readUsage(res);
  } catch {
    return { state: "offline" };
  }
}

// Reuse the same request for multiple windows without storing usage on disk.
let pending, last;
async function usage() {
  const now = Date.now();
  if (last && now >= last.cacheUntilMs - cacheMs && now < last.cacheUntilMs) return last;
  if (!pending) {
    // A window can join another window's request. Keep the original start time
    // even on cache hits, independently of Claude's older updated_at value.
    pending = download().then(result => {
      last = { ...result, startedAtMs: now, cacheUntilMs: Date.now() + cacheMs };
      return last;
    }).finally(() => { pending = undefined; });
  }
  return pending;
}
export default {
  id,
  async setup(ctx) {
    await ctx.rpc.register({ id, methods, events: {} }, { usage });
  },
};

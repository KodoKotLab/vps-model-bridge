// Window code only receives a status and numbers, never the VPS credential.
const plugin = require("@opencode/plugin");
const ui = require("@opencode/ui");

function pad(n) { return n < 10 ? "0" + n : String(n); }
function resetText(unix, now) {
  if (!unix || unix <= now) return "";
  const mins = Math.ceil((unix - now) / 60);
  const days = Math.floor(mins / 1440);
  const time = Math.floor(unix / 60) + 180;
  const wait = (days ? days + " д " : "") + Math.floor(mins / 60) % 24 + " ч " + mins % 60 + " мин";
  return "Сброс через " + wait + " (" + pad(Math.floor(time / 60) % 24) + ":" + pad(time % 60) + " МСК)";
}

function allowance(data, field, now) {
  const end = data[field + "Reset"];
  const n = data[field];
  if ((end && end <= now) || typeof n !== "number" || !(n >= 0 && n <= 100)) return null;
  return n;
}
function percent(n) { return n === null ? "—" : String(n).replace(".", ",") + "%"; }
function tone(n, stale) {
  if (n === null || stale) return "text-weak";
  return n < 20 ? "status-danger" : n <= 50 ? "status-warning" : "status-success";
}

module.exports = plugin.defineWindow((ctx) => {
  const composer = ctx.GetService("Composer");
  const server = ctx.GetService("Server");
  const system = ctx.GetService("System");
  const changed = ctx.CreateSignal();
  const popover = ctx.GetService("Popover");
  let snapshot = {};
  let status = "loading";
  let busy = false;
  let closed = false;
  let next = 0;
  let turnAt = null;
  let cacheUntil = 0;
  let previous = "";
  let lastMinute = -1;
  let lastCheck = 0;

  function active() {
    const model = composer.Model();
    return server.IsLocal() && model && model.providerId === "claude-vps";
  }

  async function refresh() {
    if (busy || closed || !active()) return;
    busy = true;
    lastCheck = system.Now();
    let result;
    changed.Fire();
    try {
      const dir = composer.Directory();
      const options = { server: "local", timeout: 14 };
      if (dir) options.directory = dir;
      const response = await server.RpcAsync("claude-vps-limits", "usage", {}, options);
      result = response.ok && response.json;
      if (result && result.output) result = result.output;
      status = result && result.state ? result.state : "service";
      if (status === "ok") snapshot = result;
      if (status === "invalid_key") snapshot = {};
    } catch (e) {
      status = "service";
    } finally {
      busy = false;
      const now = system.Now();
      // Older local services have no cache metadata. Use the window's own times then.
      const start = result && typeof result.startedAtMs === "number" ? result.startedAtMs : lastCheck;
      cacheUntil = result && typeof result.cacheUntilMs === "number" ? result.cacheUntilMs : now + 5000;
      if (turnAt !== null && start > turnAt) turnAt = null;
      next = now + (status === "ok" ? 60000 : status === "service" ? 8000 : 30000);
      if (!closed) changed.Fire();
    }
  }

  function tick() {
    if (closed) return;
    if (!active()) { previous = ""; return; }
    const now = system.Now();
    const dir = composer.Directory() || ".";
    if (previous !== dir) { previous = dir; next = cacheUntil; changed.Fire(); }
    const minute = Math.floor(now / 60000);
    if (minute !== lastMinute) { lastMinute = minute; changed.Fire(); }
    // A periodic refresh can also satisfy an idle event. A cache hit predating
    // that event must leave it pending until this service can fetch again.
    const due = turnAt === null ? next : Math.max(cacheUntil, Math.min(next, turnAt + 1500));
    if (busy || now < due) return;
    task.spawn(refresh);
  }

  function timing(now) {
    if (status === "invalid_key")
      return { stale: true, note: "Для ключа Claude VPS нужны минимум 32 печатных символа ASCII без пробелов." };
    const age = snapshot.updated ? now - snapshot.updated : -1000;
    const stale = status !== "ok" || age < -60 || age > 900;
    const messages = {
      loading: "Получаем данные…", missing: "Ключ Claude VPS не найден",
      auth: "Проверьте ключ Claude VPS", offline: "Нет связи с VPS",
      service: "Нет ответа от службы OpenCode", invalid: "Некорректный ответ VPS",
    };
    let note = age < -60 ? "Время снимка неизвестно" : age < 60 ? "Данные за последнюю минуту" :
      (age > 900 ? "Устаревшие данные" : "Данные VPS") + " · " + Math.floor(age / 60) + " мин назад";
    if (status !== "ok") note = (messages[status] || "Нет данных") + (snapshot.updated ? "\n" + note : "");
    return { stale, note };
  }

  function show() {
    popover.Toggle({ id: "details", anchorKey: "claude-limits", side: "top", align: "center", gap: 7 });
    task.spawn(refresh);
  }

  ctx.AddPopover({
    id: "details", title: "Остаток лимитов Claude VPS", width: 332,
    render: (view) => {
      const now = Math.floor(system.Now() / 1000);
      return view.Memo("details", changed.Version(), () => {
        const info = timing(now);
        const block = (label, field) => {
          const n = allowance(snapshot, field, now);
          const reset = snapshot[field + "Reset"];
          const meter = n === null || info.stale ? "neutral" : n < 20 ? "danger" : n <= 50 ? "warning" : "success";
          const caption = n === null ? "Ожидаем данные от Claude" : reset ? resetText(reset, now) : "Время сброса неизвестно";
          return ui.col({ gap: 6, w: "full" }, [
            ui.row({ align: "center", justify: "between", w: "full" }, [
              ui.text(label, { size: 13, weight: "medium", color: "text-base" }),
              ui.text(n === null ? "—" : percent(n) + " осталось",
                { size: 13, tabular: true, weight: "semibold", color: tone(n, info.stale) }),
            ]),
            n === null ? null : ui.progressBar({ value: n, max: 100, height: 5, tone: meter, w: "full" }),
            ui.text(caption, { size: 12, color: "text-weak", wrap: true }),
          ]);
        };
        return ui.col({ w: "full", pad: 14, gap: 14 }, [
          ui.row({ align: "center", justify: "between", w: "full" }, [
            ui.text("Лимиты Claude VPS", { color: "text-strong", size: 14, weight: "semibold" }),
            ui.button({ key: "reload", size: "small", text: busy ? "Загрузка…" : "Обновить",
              variant: "outline", disabled: busy, onPress: view.Handler(() => task.spawn(refresh)) }),
          ]),
          status === "invalid_key" ? null : block("5 часов", "five"),
          status === "invalid_key" ? null : block("7 дней", "week"),
          ui.text(info.note, { color: info.stale ? "status-warning" : "text-weak", size: 12, wrap: true }),
          status === "invalid_key" ? ui.text("Исправьте ключ в переменных Windows и перезапустите OpenCode вместе с локальной службой.",
            { color: "text-weak", size: 12, wrap: true }) : null,
        ]);
      });
    },
  });

  ctx.AddSlot({
    id: "remaining", at: "composer.toolbar", order: 10,
    render: (view, props) => {
      if (!active()) return null;
      const now = Math.floor(system.Now() / 1000);
      const short = allowance(snapshot, "five", now);
      const week = allowance(snapshot, "week", now);
      const compact = !!props.compact;
      const version = [changed.Version(), compact, short, week].join("-");
      return view.Memo("limits", version, () => {
        const info = timing(now);
        const stale = info.stale;
        const display = (label, n) => ui.row({ gap: 4, align: "center" }, [
          ui.text(label, { size: 12, color: "text-weak", noWrap: true }),
          ui.text(percent(n), { size: 12, weight: "semibold", color: tone(n, stale), tabular: true, noWrap: true }),
        ]);
        return ui.row({
          key: "claude-limits", h: 24, px: compact ? 3 : 7, gap: compact ? 5 : 8,
          align: "center", radius: 7, hover: "surface-hover", press: "surface-press",
          label: status === "invalid_key" ? info.note :
            "Остаток Claude VPS за 5 часов " + percent(short) + ", за неделю " + percent(week) + ". " + info.note,
          role: "button", help: status === "invalid_key" ? info.note : "Лимиты Claude VPS и время сброса",
          helpSide: "top", focusable: true, cursor: "pointer",
          onPress: view.Handler(show),
        }, status === "invalid_key" ? [
          ui.text("Проверьте ключ", { color: "status-warning", size: 12, noWrap: true }),
        ] : [
          display(compact ? "5ч" : "5 ч", short),
          ui.text("·", { color: "text-weaker", size: 12 }),
          display(compact ? "7д" : "7 д", week),
          busy || (stale && (short !== null || week !== null)) ?
            ui.text(busy ? "…" : "*", { color: "text-weak", size: 12 }) : null,
        ]);
      });
    },
  });
  // A background window may have had its timers suspended by Windows.
  function resume(focused) {
    if (!focused || closed || !active()) return;
    if (system.Now() - lastCheck >= 5000) next = 0;
    tick();
  }
  const listeners = [
    ctx.FocusChanged.Connect(resume),
    composer.FocusChanged.Connect(resume),
    server.Connected.Connect(resume),
    server.OnEvent("session.idle").Connect(() => {
      // A turn can finish between two ticks while the user is switching providers.
      // Only record the event here. Both tick and refresh require an active local model.
      if (!closed && server.IsLocal()) turnAt = system.Now();
    }),
  ];
  const timer = setInterval(tick, 2000);
  task.defer(tick);
  return () => {
    closed = true;
    clearInterval(timer);
    for (const listener of listeners) listener.Disconnect();
  };
});

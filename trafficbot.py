#!/usr/bin/env python3
"""Telegram bot + Mini App that monitors server traffic (RX+TX) against a monthly limit."""
import calendar
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl

TOKEN = os.environ["BOT_TOKEN"]
OWNER = int(os.environ["CHAT_ID"])
STATE_FILE = os.environ.get("STATE_FILE", "/var/lib/trafficbot/state.json")
IFACE = os.environ.get("IFACE") or None
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
WEBAPP_URL = (os.environ.get("WEBAPP_URL") or "").strip()  # public https URL of the Mini App
WEB_PORT = int(os.environ.get("WEB_PORT", "8080"))  # local port, put a reverse proxy in front
GIB = 1024 ** 3
API = f"https://api.telegram.org/bot{TOKEN}/"
LOCK = threading.Lock()

DEFAULTS = {
    "limit_gb": 500.0,
    "reset_day": 16,
    "thresholds": [70, 90],
    "used": 0,
    "last_raw": None,
    "period_start": None,
    "alerted": [],
    "daily": {},
}


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


# ---------- Telegram ----------
def tg(method, **params):
    req = urllib.request.Request(
        API + method,
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.load(r)
    except Exception as e:  # network errors, "message is not modified", etc.
        print("tg error:", method, e, flush=True)
        return None


def keyboard():
    rows = [[{"text": "🔄 Refresh", "callback_data": "refresh"}]]
    if WEBAPP_URL:
        rows.append([{"text": "📱 Open dashboard", "web_app": {"url": WEBAPP_URL}}])
    return {"inline_keyboard": rows}


def send(text, markup=True):
    p = {"chat_id": OWNER, "text": text}
    if markup:
        p["reply_markup"] = keyboard()
    tg("sendMessage", **p)


# ---------- Traffic ----------
def default_iface():
    with open("/proc/net/route") as f:
        for line in list(f)[1:]:
            parts = line.split()
            if parts[1] == "00000000":
                return parts[0]
    raise RuntimeError("Cannot detect default network interface; set IFACE")


def raw_bytes(iface):
    with open("/proc/net/dev") as f:
        for line in f:
            if line.strip().startswith(iface + ":"):
                nums = line.split(":", 1)[1].split()
                return int(nums[0]) + int(nums[8])  # rx + tx
    raise RuntimeError(f"Interface {iface} not found")


# ---------- Period helpers (UTC) ----------
def clamp_date(y, m, d):
    return dt.date(y, m, min(d, calendar.monthrange(y, m)[1]))


def period_bounds(today, reset_day):
    if today >= clamp_date(today.year, today.month, reset_day):
        start = clamp_date(today.year, today.month, reset_day)
    else:
        y, m = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
        start = clamp_date(y, m, reset_day)
    y, m = (start.year, start.month + 1) if start.month < 12 else (start.year + 1, 1)
    return start, clamp_date(y, m, reset_day)


# ---------- State ----------
def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    for k, v in DEFAULTS.items():
        s.setdefault(k, json.loads(json.dumps(v)))
    return s


def save_state(s):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, STATE_FILE)


STATE = load_state()
NET = IFACE or default_iface()


def tick():
    """Update counters, roll over the period, send alerts."""
    text = None
    with LOCK:
        cur = raw_bytes(NET)
        last = STATE["last_raw"]
        if last is not None:
            delta = cur - last if cur >= last else cur  # cur < last => reboot
            STATE["used"] += delta
            today = str(utcnow().date())
            STATE["daily"][today] = STATE["daily"].get(today, 0) + delta
            if len(STATE["daily"]) > 62:
                for k in sorted(STATE["daily"])[:-62]:
                    del STATE["daily"][k]
        STATE["last_raw"] = cur

        start, _ = period_bounds(utcnow().date(), STATE["reset_day"])
        if STATE["period_start"] != str(start):
            STATE["period_start"] = str(start)
            STATE["used"] = 0
            STATE["alerted"] = []

        pct = STATE["used"] / GIB / STATE["limit_gb"] * 100
        crossed = [t for t in STATE["thresholds"] if pct >= t and t not in STATE["alerted"]]
        if crossed:
            STATE["alerted"] += crossed
            text = f"⚠️ Traffic alert: {max(crossed)}% threshold reached!\n\n" + report()
        save_state(STATE)
    if text:
        send(text)


def snapshot():
    """Current numbers as a dict. Caller must hold LOCK."""
    s = STATE
    used = s["used"] / GIB
    limit = s["limit_gb"]
    now = utcnow()
    start, end = period_bounds(now.date(), s["reset_day"])
    elapsed = max((now - dt.datetime.combine(start, dt.time())).total_seconds() / 86400, 0.25)
    avg = used / elapsed
    days = []
    for i in range(13, -1, -1):
        d = str(now.date() - dt.timedelta(days=i))
        days.append({"date": d, "gb": round(s["daily"].get(d, 0) / GIB, 2)})
    return {
        "used_gb": round(used, 2),
        "limit_gb": limit,
        "percent": round(used / limit * 100, 1),
        "remaining_gb": round(max(limit - used, 0), 2),
        "period_start": str(start),
        "period_end": str(end),
        "days_left": (end - now.date()).days,
        "daily_avg_gb": round(avg, 2),
        "projected_gb": round(avg * (end - start).days, 1),
        "thresholds": sorted(s["thresholds"]),
        "reset_day": s["reset_day"],
        "iface": NET,
        "days": days,
    }


def report():
    d = snapshot()
    filled = min(20, int(round(d["percent"] / 5)))
    bar = "█" * filled + "░" * (20 - filled)
    return (
        f"📊 Traffic Usage\n{bar}\n"
        f"Used: {d['used_gb']:.1f} / {d['limit_gb']:g} GB ({d['percent']:.1f}%)\n"
        f"Remaining: {d['remaining_gb']:.1f} GB\n"
        f"Period: {d['period_start']} → {d['period_end']} (resets in {d['days_left']}d)\n"
        f"Daily avg: {d['daily_avg_gb']:.1f} GB/day\n"
        f"Projected: {d['projected_gb']:.0f} GB by period end\n"
        f"Alerts at: {', '.join(str(t) + '%' for t in d['thresholds'])}\n"
        f"Interface: {d['iface']}"
    )


# ---------- Settings (shared by bot commands and Mini App) ----------
def apply_setting(action, value):
    """Change a setting. Caller must hold LOCK. Raises ValueError on bad input."""
    s = STATE
    if action == "alerts":
        parts = value if isinstance(value, (list, tuple)) else re.split(r"[,\s]+", str(value).strip())
        ts = sorted({int(float(p)) for p in parts if str(p).strip() != ""})
        if not ts or len(ts) > 10 or any(t < 1 or t > 100 for t in ts):
            raise ValueError("Alerts must be 1-10 numbers between 1 and 100")
        s["thresholds"] = ts
        pct = s["used"] / GIB / s["limit_gb"] * 100
        s["alerted"] = [t for t in ts if pct >= t]  # no instant spam
    elif action == "limit":
        v = float(value)
        if not 0 < v <= 1_000_000:
            raise ValueError("Limit must be greater than 0")
        s["limit_gb"] = v
        pct = s["used"] / GIB / v * 100
        s["alerted"] = [t for t in s["thresholds"] if pct >= t]
    elif action == "reset":
        d = int(float(value))
        if not 1 <= d <= 31:
            raise ValueError("Reset day must be between 1 and 31")
        s["reset_day"] = d
        s["period_start"] = str(period_bounds(utcnow().date(), d)[0])
    elif action == "calibrate":
        v = float(value)
        if v < 0:
            raise ValueError("Usage cannot be negative")
        s["used"] = int(v * GIB)
        s["last_raw"] = raw_bytes(NET)
        pct = v / s["limit_gb"] * 100
        s["alerted"] = [t for t in s["thresholds"] if pct >= t]
    else:
        raise ValueError("Unknown action")
    save_state(s)


HELP = (
    "Commands:\n"
    "/usage - show current usage\n"
    "/app - open the dashboard (Mini App)\n"
    "/setalert 70 90 - set alert thresholds (percent)\n"
    "/setlimit 500 - set monthly limit (GB)\n"
    "/setreset 16 - set billing reset day (1-31, UTC)\n"
    "/calibrate 38 - set current usage to the provider's value (GB)\n"
    "/help - this message"
)


def handle(text):
    parts = text.strip().split()
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]
    try:
        if cmd in ("/start", "/help"):
            send(HELP, markup=False)
            return
        if cmd == "/app":
            if not WEBAPP_URL:
                send("Mini App is not configured (WEBAPP_URL is not set).", False)
                return
            tg("sendMessage", chat_id=OWNER, text="Open the dashboard:",
               reply_markup={"inline_keyboard": [[{"text": "📱 Open dashboard", "web_app": {"url": WEBAPP_URL}}]]})
            return
        actions = {"/setalert": "alerts", "/setlimit": "limit", "/setreset": "reset", "/calibrate": "calibrate"}
        if cmd in actions:
            with LOCK:
                apply_setting(actions[cmd], args if cmd == "/setalert" else args[0])
        elif cmd != "/usage":
            send("Unknown command. Try /help", False)
            return
        with LOCK:
            msg = report()
        send(msg)
    except (IndexError, ValueError):
        send("Invalid arguments. See /help", False)


# ---------- Mini App web server ----------
def verify_init_data(init_data):
    """Validate Telegram WebApp initData (HMAC) and that it belongs to the owner."""
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))
        got = data.pop("hash", "")
        check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not got or not hmac.compare_digest(calc, got):
            return False
        if time.time() - int(data.get("auth_date", "0")) > 86400:
            return False
        return int(json.loads(data["user"])["id"]) == OWNER
    except Exception:
        return False


class Web(BaseHTTPRequestHandler):
    server_version = "TrafficBot"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj))

    def do_GET(self):
        if self.path.split("?")[0] in ("/", "/index.html"):
            self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        else:
            self._json(404, {"error": "Not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/api/usage", "/api/settings"):
            return self._json(404, {"error": "Not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 20000:
                raise ValueError
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json(400, {"error": "Bad request"})
        if not verify_init_data(str(body.get("initData", ""))):
            return self._json(401, {"error": "Unauthorized. Open this page from your Telegram bot."})
        try:
            if path == "/api/usage":
                try:
                    tick()
                except Exception as e:
                    print("tick error:", e, flush=True)
            with LOCK:
                if path == "/api/settings":
                    apply_setting(body.get("action"), body.get("value"))
                snap = snapshot()
            self._json(200, snap)
        except (ValueError, TypeError, KeyError) as e:
            self._json(400, {"error": str(e) or "Invalid value"})


def start_web():
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", WEB_PORT), Web)
    except OSError as e:
        print("web server not started:", e, flush=True)
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Mini App server on 127.0.0.1:{WEB_PORT}", flush=True)


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Traffic Monitor</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{
  --bg:var(--tg-theme-bg-color,#17212b);
  --card:var(--tg-theme-secondary-bg-color,#232e3c);
  --text:var(--tg-theme-text-color,#f5f5f5);
  --hint:var(--tg-theme-hint-color,#7d8b99);
  --accent:var(--tg-theme-button-color,#2ea6ff);
  --accent-text:var(--tg-theme-button-text-color,#fff);
  --ok:#34c759; --warn:#ff9f0a; --bad:#ff453a;
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;padding:16px 16px 32px;background:var(--bg);color:var(--text);
  font:15px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
h1{font-size:20px;margin:4px 0 2px}
.sub{color:var(--hint);font-size:13px;margin-bottom:16px}
.card{background:var(--card);border-radius:16px;padding:16px;margin-bottom:12px}
.gauge{position:relative;width:200px;height:200px;margin:4px auto 8px}
.gauge svg{transform:rotate(-90deg)}
.gauge .c{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center}
.pct{font-size:40px;font-weight:700}
.of{color:var(--hint);font-size:13px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.stat{background:var(--card);border-radius:14px;padding:12px}
.stat b{display:block;font-size:18px;margin-top:2px}
.stat span{color:var(--hint);font-size:12px}
h2{font-size:14px;margin:0 0 12px;color:var(--hint);font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.bars{display:flex;align-items:flex-end;gap:4px;height:110px}
.bar{flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;height:100%}
.bar i{display:block;width:100%;min-height:2px;border-radius:4px 4px 0 0;background:var(--accent);opacity:.9}
.bar small{font-size:9px;color:var(--hint);margin-top:4px}
.row{display:flex;gap:8px;margin-bottom:12px;align-items:flex-end}
.row:last-child{margin-bottom:0}
.f{flex:1}
label{display:block;color:var(--hint);font-size:12px;margin-bottom:4px}
input{width:100%;padding:10px 12px;border-radius:10px;border:1px solid rgba(127,127,127,.3);
  background:var(--bg);color:var(--text);font-size:15px;outline:none}
input:focus{border-color:var(--accent)}
button{padding:10px 16px;border:0;border-radius:10px;background:var(--accent);color:var(--accent-text);
  font-size:15px;font-weight:600;cursor:pointer}
button:disabled{opacity:.5}
.hint{color:var(--hint);font-size:12px;margin-top:-6px;margin-bottom:12px}
#toast{position:fixed;left:16px;right:16px;bottom:20px;padding:12px 14px;border-radius:12px;
  background:#000c;color:#fff;text-align:center;opacity:0;transition:.25s;pointer-events:none}
#toast.show{opacity:1}
#err{display:none;text-align:center;padding:40px 16px;color:var(--hint)}
</style>
</head>
<body>
<div id="err"></div>
<div id="app" style="display:none">
  <h1>Traffic Monitor</h1>
  <div class="sub" id="period">&nbsp;</div>

  <div class="card">
    <div class="gauge">
      <svg width="200" height="200" viewBox="0 0 120 120">
        <circle cx="60" cy="60" r="54" fill="none" stroke="rgba(127,127,127,.2)" stroke-width="10"/>
        <circle id="ring" cx="60" cy="60" r="54" fill="none" stroke="var(--ok)" stroke-width="10"
                stroke-linecap="round" stroke-dasharray="0 340" style="transition:stroke-dasharray .6s,stroke .3s"/>
      </svg>
      <div class="c"><div class="pct" id="pct">0%</div><div class="of" id="of">0 / 0 GB</div></div>
    </div>
  </div>

  <div class="grid" style="margin-bottom:12px">
    <div class="stat"><span>Remaining</span><b id="rem">-</b></div>
    <div class="stat"><span>Resets in</span><b id="left">-</b></div>
    <div class="stat"><span>Daily average</span><b id="avg">-</b></div>
    <div class="stat"><span>Projected total</span><b id="proj">-</b></div>
  </div>

  <div class="card">
    <h2>Last 14 days</h2>
    <div class="bars" id="bars"></div>
  </div>

  <div class="card">
    <h2>Settings</h2>
    <div class="row">
      <div class="f"><label for="in-alerts">Alert thresholds (%)</label>
        <input id="in-alerts" inputmode="numeric" placeholder="70, 90"></div>
      <button data-a="alerts" data-i="in-alerts">Save</button>
    </div>
    <div class="row">
      <div class="f"><label for="in-limit">Monthly limit (GB)</label>
        <input id="in-limit" type="number" inputmode="decimal" min="1"></div>
      <button data-a="limit" data-i="in-limit">Save</button>
    </div>
    <div class="row">
      <div class="f"><label for="in-reset">Reset day of month (UTC)</label>
        <input id="in-reset" type="number" inputmode="numeric" min="1" max="31"></div>
      <button data-a="reset" data-i="in-reset">Save</button>
    </div>
    <div class="row">
      <div class="f"><label for="in-cal">Set used traffic to (GB)</label>
        <input id="in-cal" type="number" inputmode="decimal" min="0" placeholder="Provider's value"></div>
      <button data-a="calibrate" data-i="in-cal">Apply</button>
    </div>
    <div class="hint" id="iface"></div>
  </div>
</div>
<div id="toast"></div>

<script>
const tg = window.Telegram && window.Telegram.WebApp;
const $ = id => document.getElementById(id);
const C = 2 * Math.PI * 54;
let filled = false;

function toast(msg){
  const t = $('toast'); t.textContent = msg; t.classList.add('show');
  clearTimeout(toast.h); toast.h = setTimeout(() => t.classList.remove('show'), 2200);
}
function fail(msg){ $('app').style.display='none'; const e=$('err'); e.style.display='block'; e.textContent=msg; }

async function api(path, body){
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(Object.assign({initData: tg.initData}, body || {}))});
  const j = await r.json().catch(() => ({}));
  if(!r.ok){ const e = new Error(j.error || ('HTTP ' + r.status)); e.status = r.status; throw e; }
  return j;
}

function render(d){
  $('err').style.display='none'; $('app').style.display='block';
  const p = Math.min(d.percent, 100);
  const ts = d.thresholds, lo = ts[0], hi = ts[ts.length - 1];
  const color = d.percent >= hi ? 'var(--bad)' : d.percent >= lo ? 'var(--warn)' : 'var(--ok)';
  const ring = $('ring');
  ring.setAttribute('stroke-dasharray', (p / 100 * C) + ' ' + C);
  ring.setAttribute('stroke', color);
  $('pct').textContent = d.percent.toFixed(1) + '%';
  $('of').textContent = d.used_gb.toFixed(1) + ' / ' + d.limit_gb + ' GB';
  $('period').textContent = d.period_start + '  →  ' + d.period_end;
  $('rem').textContent = d.remaining_gb.toFixed(1) + ' GB';
  $('left').textContent = d.days_left + (d.days_left === 1 ? ' day' : ' days');
  $('avg').textContent = d.daily_avg_gb.toFixed(1) + ' GB/day';
  $('proj').textContent = d.projected_gb.toFixed(0) + ' GB';
  $('proj').style.color = d.projected_gb > d.limit_gb ? 'var(--bad)' : '';
  $('iface').textContent = 'Interface: ' + d.iface;

  const max = Math.max.apply(null, d.days.map(x => x.gb).concat([0.1]));
  const bars = $('bars'); bars.textContent = '';
  d.days.forEach(x => {
    const b = document.createElement('div'); b.className = 'bar'; b.title = x.date + ': ' + x.gb + ' GB';
    const i = document.createElement('i'); i.style.height = Math.max(x.gb / max * 88, 2) + '%';
    const s = document.createElement('small'); s.textContent = x.date.slice(8);
    b.appendChild(i); b.appendChild(s); bars.appendChild(b);
  });

  if(!filled){
    $('in-alerts').value = ts.join(', ');
    $('in-limit').value = d.limit_gb;
    $('in-reset').value = d.reset_day;
    filled = true;
  }
}

async function load(){
  try { render(await api('/api/usage')); }
  catch(e){ if(e.status === 401 || e.status === 400) fail(e.message); }
}

document.querySelectorAll('button[data-a]').forEach(btn => btn.addEventListener('click', async () => {
  const inp = $(btn.dataset.i);
  if(inp.value.trim() === ''){ toast('Enter a value first'); return; }
  btn.disabled = true;
  try {
    render(await api('/api/settings', {action: btn.dataset.a, value: inp.value}));
    if(btn.dataset.a === 'calibrate') inp.value = '';
    toast('Saved');
    if(tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred('success');
  } catch(e){
    toast(e.message);
    if(tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred('error');
  }
  btn.disabled = false;
}));

if(!tg || !tg.initData){
  fail('Open this page from your Telegram bot.');
} else {
  tg.ready(); tg.expand();
  load(); setInterval(load, 30000);
}
</script>
</body>
</html>
"""


# ---------- Main loop ----------
def ticker():
    while True:
        try:
            tick()
        except Exception as e:
            print("tick error:", e, flush=True)
        time.sleep(POLL_SECONDS)


def main():
    tg("setMyCommands", commands=[
        {"command": "usage", "description": "Show current usage"},
        {"command": "app", "description": "Open the dashboard"},
        {"command": "setalert", "description": "Set alert thresholds, e.g. 70 90"},
        {"command": "setlimit", "description": "Set monthly limit in GB"},
        {"command": "setreset", "description": "Set reset day of month"},
        {"command": "calibrate", "description": "Set usage to provider value (GB)"},
        {"command": "help", "description": "Help"},
    ])
    if WEBAPP_URL:
        tg("setChatMenuButton", chat_id=OWNER,
           menu_button={"type": "web_app", "text": "Dashboard", "web_app": {"url": WEBAPP_URL}})
    start_web()
    threading.Thread(target=ticker, daemon=True).start()
    offset = 0
    while True:
        res = tg("getUpdates", offset=offset, timeout=30)
        if not res or not res.get("ok"):
            time.sleep(5)
            continue
        for u in res["result"]:
            offset = u["update_id"] + 1
            msg = u.get("message")
            cb = u.get("callback_query")
            if msg and msg["chat"]["id"] == OWNER and msg.get("text", "").startswith("/"):
                handle(msg["text"])
            elif cb and cb["message"]["chat"]["id"] == OWNER:
                tg("answerCallbackQuery", callback_query_id=cb["id"])
                try:
                    tick()
                except Exception as e:
                    print("tick error:", e, flush=True)
                with LOCK:
                    txt = report()
                tg("editMessageText", chat_id=OWNER, message_id=cb["message"]["message_id"],
                   text=txt, reply_markup=keyboard())


if __name__ == "__main__":
    main()

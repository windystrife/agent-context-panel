#!/usr/bin/env python3
"""
Qwen Code Desktop - conversation context monitor.

Qwen Code Desktop (v0.0.5, built by Craft Docs Ltd. on @craft-agent/*) tracks
token usage but never shows it: the only `contextWindow` string in its UI is the
provider-setup field label. This rebuilds the panel it is missing, from the
records the app already writes:

  ~/.qwen/usage/token-usage-YYYY-MM.jsonl   per request: input/output/cached/thoughts
  ~/.qwen/usage_record.jsonl                per session: project, tools, files, skills
  ~/.qwen/settings.json                     contextWindowSize per configured model
  ~/.craft-agent/workspaces/*/sessions/     session status / thinking level
  ~/.dscode/models.json                     price table (reused, optional)

Read-only. Stdlib only.

  python3 monitor.py --port 8098
"""

import argparse
import json
import os
import re
import errno
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_CONTEXT = 128000

# A WSL drive mount (/mnt/h, /mnt/c) can die under a running distro: every read
# then fails with EIO, while a fresh mount of the same drive works. Seen
# 2026-11-30. Every reader here swallows OSError, so a dead mount used to look
# exactly like "no usage records yet". Only EIO counts: that is what was seen,
# and it is the one error a distro restart is known to cure.
DEAD_MOUNT_ERRNOS = {errno.EIO}
DEAD_CHECKS_BEFORE_EXIT = 3     # consecutive failing checks, about 2 s apart
EXIT_MOUNT_DEAD = 75            # EX_TEMPFAIL; autostart-monitor.ps1 restarts the distro on it


def win_homes():
    """Home directories to search: this user's, plus every Windows profile
    reachable from here. Lets one script work natively and from inside WSL,
    without hard-coding a user name. Set WIN_USER to pin one."""
    homes = [os.path.expanduser("~")]
    pinned = os.environ.get("WIN_USER")
    if pinned:
        homes = [f"/mnt/c/Users/{pinned}", f"C:/Users/{pinned}"] + homes
    skip = {"public", "default", "default user", "all users", "defaultuser0"}
    for root in ("/mnt/c/Users", "C:/Users"):
        try:
            for n in sorted(os.listdir(root)):
                if n.lower() in skip:
                    continue
                p = os.path.join(root, n)
                if os.path.isdir(p):
                    homes.append(p)
        except OSError:
            pass
    return homes


def candidates(*names):
    return [os.path.join(h, n) for h in win_homes() for n in names]


def first_existing(paths):
    for p in paths:
        if os.path.exists(p):
            return p
    return None


def to_local_path(win_path):
    """H:\\x\\y -> /mnt/h/x/y when running under WSL; unchanged on Windows."""
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", win_path or "")
    if m and os.path.isdir("/mnt"):
        return "/mnt/%s/%s" % (m.group(1).lower(), m.group(2).replace("\\", "/"))
    return win_path


def daemon_workspace():
    """Workspace the v0.2.x `qwen serve` daemon is bound to, from its log.

    v0.2.x moved all data inside the workspace folder, and nothing else on disk
    records which folder that is. The daemon prints it on every start:
      qwen serve listening on http://127.0.0.1:64600 (mode=http-bridge, workspace=H:\\...)
    The newest such line wins.
    """
    log = first_existing(candidates(
        "AppData/Local/com.alibaba.qwen-code/logs/desktop-runtime.log"))
    if not log:
        return None
    found = None
    try:
        with open(log, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "qwen serve listening on" in line and "workspace=" in line:
                    m = re.search(r"workspace=([^)]+)\)", line)
                    if m:
                        found = m.group(1).strip()
    except OSError:
        return None
    if not found:
        return None
    local = to_local_path(found)
    return local if os.path.isdir(local) else None


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def read_jsonl(path):
    rows = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


class Monitor:
    def __init__(self, qwen_dir, craft_dir, dscode_models):
        self.qwen_dir = qwen_dir
        self.craft_dir = craft_dir
        self.dscode_models = dscode_models
        self.lock = threading.Lock()
        self.snap = {"sessions": [], "totals": {}, "error": None}
        self.billing = None          # openrouter_billing.Billing, when a key is available
        self.opencode = None         # opencode_go_usage.OpenCodeGo, when a key is available

    # -- static config -----------------------------------------------------
    def load_context_windows(self):
        """Model id -> context window. Authoritative source is the user's own
        Qwen settings; DSCode's table fills any gap."""
        ctx, active = {}, None
        s = read_json(os.path.join(self.qwen_dir, "settings.json"), {}) or {}
        active = (s.get("model") or {}).get("name")
        for prov in (s.get("modelProviders") or {}).get("openai", []) or []:
            size = (prov.get("generationConfig") or {}).get("contextWindowSize")
            if prov.get("id") and size:
                ctx[prov["id"]] = int(size)
        if self.dscode_models:
            d = read_json(self.dscode_models, {}) or {}
            for prov in (d.get("providers") or {}).values():
                for m in prov.get("models", []) or []:
                    if m.get("id") and m.get("contextWindow"):
                        ctx.setdefault(m["id"], int(m["contextWindow"]))
        return ctx, active

    def load_prices(self):
        """Model id -> {input, output, cacheRead} in USD per 1M tokens."""
        prices = {}
        if not self.dscode_models:
            return prices
        d = read_json(self.dscode_models, {}) or {}
        for prov in (d.get("providers") or {}).values():
            for m in prov.get("models", []) or []:
                if m.get("id") and isinstance(m.get("cost"), dict):
                    prices.setdefault(m["id"], m["cost"])
        return prices

    def load_session_meta(self):
        meta = {}
        if not self.craft_dir or not os.path.isdir(self.craft_dir):
            return meta
        for ws in os.listdir(self.craft_dir):
            sdir = os.path.join(self.craft_dir, ws, "sessions")
            if not os.path.isdir(sdir):
                continue
            for sid in os.listdir(sdir):
                rows = read_jsonl(os.path.join(sdir, sid, "session.jsonl"))
                if rows:
                    r = rows[0]
                    meta[sid] = {
                        "workspace": ws,
                        "status": r.get("sessionStatus"),
                        "thinking": r.get("thinkingLevel"),
                        "flagged": bool(r.get("isFlagged")),
                        "unread": bool(r.get("hasUnread")),
                    }
        return meta

    # -- refresh -----------------------------------------------------------
    def refresh(self):
        usage_dir = os.path.join(self.qwen_dir, "usage")
        records = []
        if os.path.isdir(usage_dir):
            for fn in sorted(os.listdir(usage_dir)):
                if fn.startswith("token-usage-") and fn.endswith(".jsonl"):
                    records.extend(read_jsonl(os.path.join(usage_dir, fn)))
        records.sort(key=lambda r: r.get("timestamp") or "")

        rollup = {}
        for r in read_jsonl(os.path.join(self.qwen_dir, "usage_record.jsonl")):
            sid = r.get("sessionId")
            if not sid:
                continue
            cur = rollup.setdefault(sid, {"project": r.get("project"), "tools": 0,
                                          "files_add": 0, "files_del": 0, "skills": 0})
            cur["project"] = r.get("project") or cur["project"]
            cur["tools"] += (r.get("tools") or {}).get("totalCalls", 0)
            cur["skills"] += (r.get("skills") or {}).get("totalCalls", 0)
            cur["files_add"] += (r.get("files") or {}).get("linesAdded", 0)
            cur["files_del"] += (r.get("files") or {}).get("linesRemoved", 0)

        ctx_windows, active_model = self.load_context_windows()
        prices = self.load_prices()
        meta = self.load_session_meta()

        sessions = {}
        for r in records:
            sid = r.get("sessionId")
            if not sid:
                continue
            s = sessions.setdefault(sid, {
                "session": sid, "requests": 0, "input": 0, "output": 0,
                "cached": 0, "thoughts": 0, "latency_ms": 0,
                "models": {}, "first": r.get("timestamp"), "last": None,
            })
            s["requests"] += 1
            s["input"] += r.get("inputTokens", 0)
            s["output"] += r.get("outputTokens", 0)
            s["cached"] += r.get("cachedTokens", 0)
            s["thoughts"] += r.get("thoughtsTokens", 0)
            s["latency_ms"] += r.get("apiDurationMs", 0)
            s["last"] = r.get("timestamp")
            s["last_input"] = r.get("inputTokens", 0)
            s["last_output"] = r.get("outputTokens", 0)
            s["last_cached"] = r.get("cachedTokens", 0)
            s["model"] = r.get("model")
            s["models"][r.get("model")] = s["models"].get(r.get("model"), 0) + 1

        out, tot = [], {"requests": 0, "input": 0, "output": 0, "cached": 0, "cost": 0.0}
        for sid, s in sessions.items():
            window = ctx_windows.get(s["model"], DEFAULT_CONTEXT)
            used = s["last_input"]
            s["context_window"] = window
            s["context_used"] = used
            s["context_pct"] = 100.0 * used / window if window else None
            s["context_available"] = max(0, window - used)
            s["cache_pct"] = 100.0 * s["cached"] / s["input"] if s["input"] else 0.0
            s["last_cache_pct"] = (100.0 * s["last_cached"] / s["last_input"]
                                   if s["last_input"] else 0.0)

            # OpenRouter routing shortcuts (":floor", ":nitro") ride on the model
            # id; the price table is keyed by the bare id.
            p = prices.get(s["model"]) or prices.get((s["model"] or "").split(":")[0]) or {}
            billed_input = max(0, s["input"] - s["cached"])
            s["cost"] = (billed_input * float(p.get("input", 0) or 0)
                         + s["cached"] * float(p.get("cacheRead", 0) or 0)
                         + s["output"] * float(p.get("output", 0) or 0)) / 1_000_000.0
            s["priced"] = bool(p)
            s["cost_estimate"] = s["cost"]
            s["cost_source"] = "estimate" if s["priced"] else "none"

            # Replace the price-table guess with what OpenRouter actually billed.
            # The estimate was measured 2.00x low: it cannot know which of ~12
            # providers served a request. While the backfill is still resolving
            # generations, blend billed (resolved share) with the estimate for
            # the rest, and say so, instead of showing a number that looks final.
            if self.billing is not None:
                b = self.billing.session(sid)
                s["billed_resolved"], s["billed_total"] = b["resolved"], b["total"]
                s["providers"] = b["providers"]
                if b["total"]:
                    if b["resolved"] >= b["total"]:
                        s["cost"], s["cost_source"] = b["billed"], "billed"
                    elif b["resolved"]:
                        rest = s["cost_estimate"] * (1.0 - b["resolved"] / b["total"])
                        s["cost"], s["cost_source"] = b["billed"] + rest, "partial"
                    s["priced"] = True

            s.update(meta.get(sid, {}))
            s.update({k: v for k, v in (rollup.get(sid) or {}).items()})
            out.append(s)

            tot["requests"] += s["requests"]
            tot["input"] += s["input"]
            tot["output"] += s["output"]
            tot["cached"] += s["cached"]
            tot["cost"] += s["cost"]

        out.sort(key=lambda s: s["last"] or "", reverse=True)
        with self.lock:
            self.snap = {
                "sessions": out,
                "totals": tot,
                "active_model": active_model,
                "context_windows": ctx_windows,
                "qwen_dir": self.qwen_dir,
                "craft_dir": self.craft_dir,
                "priced_from": self.dscode_models,
                "billing": self.billing.summary() if self.billing is not None else None,
                "opencode_go": self.opencode.summary() if self.opencode is not None else None,
                "updated": time.strftime("%H:%M:%S"),
            }

    publish_path = None

    def publish(self):
        """Write a trimmed snapshot where the in-app panel can read it.

        Qwen Code Desktop 0.2.x serves its UI from a local daemon whose CSP is
        `connect-src 'self'`, so the panel cannot fetch this server's port. The
        daemon does serve web-shell/assets/* publicly on its own origin, and
        reads those files live from disk, so a JSON dropped there is reachable.
        Written to a temp name and renamed, so a poll never sees half a file.
        """
        if not self.publish_path:
            return
        snap = self.get()
        slim = {
            "published_at": time.time(),
            "active_model": snap.get("active_model"),
            "totals": snap.get("totals"),
            "billing": snap.get("billing"),
            "opencode_go": {"limits": (snap.get("opencode_go") or {}).get("limits")},
            "sessions": (snap.get("sessions") or [])[:5],
        }
        tmp = self.publish_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(slim, f)
            os.replace(tmp, self.publish_path)
        except OSError:
            pass          # the app may be mid-update; try again next tick

    def check_paths(self):
        """Can the directories this monitor depends on still be listed?

        Returns (error text or None, dead) where dead means a mount answered
        with an errno in DEAD_MOUNT_ERRNOS. A missing directory is reported
        but is not "dead": restarting WSL would not bring it back.
        """
        paths = [self.qwen_dir]
        if self.publish_path:
            paths.append(os.path.dirname(self.publish_path))
        errors, dead = [], False
        for p in paths:
            try:
                os.listdir(p)
            except OSError as e:
                errors.append(f"{p}: {e.strerror or e}")
                dead = dead or e.errno in DEAD_MOUNT_ERRNOS
        return ("; ".join(errors) or None), dead

    def loop(self, interval=2.0):
        dead_checks = 0
        while True:
            err, dead = self.check_paths()
            dead_checks = dead_checks + 1 if dead else 0
            if dead_checks >= DEAD_CHECKS_BEFORE_EXIT:
                # Serving on would only show an empty dashboard. Exit with a
                # code the launcher reads as "restart the distro".
                print(f"qwen-monitor: {err} ({dead_checks} checks in a row).\n"
                      f"  The WSL drive mount is dead; a new wsl session joins the same\n"
                      f"  dead mount. Restart the distro (wsl --terminate <name>).\n"
                      f"  Exiting with {EXIT_MOUNT_DEAD}.", file=sys.stderr, flush=True)
                os._exit(EXIT_MOUNT_DEAD)
            try:
                self.refresh()
                self.publish()
            except Exception as e:                      # never die on bad data
                with self.lock:
                    self.snap = dict(self.snap, error=f"{type(e).__name__}: {e}")
            if err:
                with self.lock:
                    self.snap = dict(self.snap, error=err)
            time.sleep(interval)

    def get(self):
        with self.lock:
            return dict(self.snap)


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<title>Qwen Code Desktop - context</title>
<style>
:root{--bg:#16181d;--card:#1e2128;--line:#2c313b;--fg:#e6e8ec;--dim:#8b93a1;
      --ok:#818cf8;--warn:#fbbf24;--bad:#f87171;--green:#4ade80}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);padding:20px;
     font:14px/1.5 ui-sans-serif,system-ui,"Segoe UI",sans-serif}
h1{font-size:15px;margin:0 0 3px;font-weight:600}
.sub{color:var(--dim);font-size:12px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px;margin-bottom:14px}
.label{color:var(--dim);font-size:12px}
.big{font-size:26px;font-weight:650;letter-spacing:-.5px}
.row{display:flex;align-items:center;gap:22px;flex-wrap:wrap}
.sep{border-top:1px solid var(--line);margin:14px 0}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.box{background:#191c22;border:1px solid var(--line);border-radius:10px;padding:11px 13px}
.bar{height:7px;background:#0f1116;border-radius:4px;overflow:hidden;margin-top:8px}
.bar>i{display:block;height:100%;border-radius:4px}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th{text-align:left;color:var(--dim);font-weight:500;padding:7px 9px;border-bottom:1px solid var(--line)}
td{padding:7px 9px;border-bottom:1px solid #23262d;white-space:nowrap}
tr:last-child td{border-bottom:none}
tr.sel td{background:#232735}
.mono{font-variant-numeric:tabular-nums}
.right{text-align:right}
.pill{display:inline-block;padding:1px 8px;border-radius:20px;font-size:11px;background:#272b34;color:var(--dim)}
.clk{cursor:pointer}
</style></head><body>
<h1>Qwen Code Desktop - conversation context</h1>
<div class="sub" id="sub">loading...</div>
<div class="card" id="panel"></div>
<div class="card" id="spend"></div>
<div class="card" id="ocgo"></div>
<div class="card"><div class="label" style="margin-bottom:9px">Sessions (click one to inspect)</div>
<div style="overflow-x:auto"><table id="tbl"></table></div></div>
<script>
let sel=null, last=null;
const f=(n,d=0)=>n==null?"-":Number(n).toLocaleString(undefined,{minimumFractionDigits:d,maximumFractionDigits:d});
const k=n=>n==null?"-":n>=1e6?(n/1e6).toFixed(1)+"m":n>=1e3?Math.round(n/1e3)+"k":String(n);
const col=p=>p>=90?"var(--bad)":p>=70?"var(--warn)":"var(--ok)";
// Sessions often cost a fraction of a cent; fixed 2dp renders them all as
// "$0.00", which reads as "no estimate" instead of "cheap".
// Where the cost figure comes from. "billed" is OpenRouter's own charge per
// generation; "partial" means the backfill is still resolving generations;
// "estimate" is the price table, measured 2x low for multi-provider routing.
function costLabel(x){
  if(x.cost_source==="billed") return "Cost (billed)";
  if(x.cost_source==="partial") return "Cost (billed "+x.billed_resolved+"/"+x.billed_total+")";
  return "Cost (est.)";
}
function spendCard(b){
  if(!b) return '<div class="label">OpenRouter billing is off (no key found).</div>';
  const a=b.account||{};
  const cell=(l,v)=>`<div class="box"><div class="label">${l}</div><div class="big mono">${v==null?"-":money(v,true)}</div></div>`;
  const prov=b.generations?` · ${b.resolved}/${b.generations} generations reconciled`:"";
  return `<div class="label" style="margin-bottom:9px">OpenRouter account spend (all apps on this key)${prov}</div>
   <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px">
     ${cell("Today",a.usage_daily)}${cell("This week",a.usage_weekly)}${cell("This month",a.usage_monthly)}
     ${cell("All time",a.usage)}${cell("Balance",a.balance)}
   </div>
   ${b.account_error?`<div class="label" style="margin-top:8px">account lookup failed: ${b.account_error}</div>`:""}`;
}
function untilText(iso){
  const s=(new Date(iso)-Date.now())/1000;
  if(!(s>0)) return "now";
  const h=Math.floor(s/3600), m=Math.floor(s%3600/60);
  return h>=48 ? Math.floor(h/24)+"d" : (h?h+"h ":"")+m+"m";
}
// OpenCode Go is a subscription: the truth is the account-wide limit standing
// from /usage. Per-model rows are measured requests/tokens from Qwen's logs,
// priced from the catalog - an estimate, since OpenCode's per-response `cost`
// field is always "0" and there is no per-model usage figure to check against.
function ocgoCard(o){
  if(!o) return '<div class="label">OpenCode Go: off (no key found).</div>';
  const L=o.limits||{};
  const win=(label,w)=>{
    const x=L[w]||{}, p=x.percent;
    const c=p>=90?"var(--bad)":p>=70?"var(--warn)":"var(--green)";
    return `<div class="box"><div class="label">${label} · ${x.status||"-"}</div>
      <div class="big mono">${p==null?"-":p+"%"}</div>
      <div class="bar"><i style="width:${Math.min(100,p||0)}%;background:${c}"></i></div>
      <div class="label">resets in ${x.resetsAt?untilText(x.resetsAt):"-"}</div></div>`;
  };
  const rows=Object.entries(o.models||{}).sort((a,b)=>b[1].requests-a[1].requests).map(([m,v])=>
    `<tr><td>${m}</td><td class="mono right">${v.requests}</td><td class="mono right">${k(v.input)}</td>
     <td class="mono right">${k(v.output)}</td><td class="mono right">${money(v.est.month,true)}</td>
     <td class="mono right">${v.budget_month?"$"+v.budget_month:"-"}</td>
     <td class="mono right">${v.est_pct?f(v.est_pct.month,1)+"%":"-"}</td></tr>`).join("");
  return `<div class="label" style="margin-bottom:9px">OpenCode Go subscription · account-wide limits${o.limits_error?" · lookup failed: "+o.limits_error:""}</div>
   <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px">
     ${win("5-hour","rolling")}${win("Week","weekly")}${win("Month","monthly")}</div>
   <div class="label" style="margin:12px 0 6px">Per model via Qwen — requests &amp; tokens measured, $ estimated from the catalog</div>
   ${rows?`<div style="overflow-x:auto"><table><tr><th>model</th><th class="right">req</th><th class="right">in</th><th class="right">out</th><th class="right">est. $ month</th><th class="right">budget</th><th class="right">est. %</th></tr>${rows}</table></div>`
         :'<div class="label">No OpenCode Go requests from Qwen yet.</div>'}`;
}
function money(v,priced){
  if(!priced) return "no price";
  if(v==null) return "-";
  if(v>=1) return "$"+v.toFixed(2);
  if(v>=0.01) return "$"+v.toFixed(3);
  if(v>0) return "$"+v.toFixed(4);
  return "$0";
}
function ring(pct){
  const C=2*Math.PI*54, off=C*(1-Math.min(100,pct||0)/100);
  return `<svg width="132" height="132" viewBox="0 0 132 132">
   <circle cx="66" cy="66" r="54" fill="none" stroke="#0f1116" stroke-width="11"/>
   <circle cx="66" cy="66" r="54" fill="none" stroke="${col(pct)}" stroke-width="11"
     stroke-linecap="round" stroke-dasharray="${C}" stroke-dashoffset="${off}"
     transform="rotate(-90 66 66)"/>
   <text x="66" y="62" text-anchor="middle" fill="#e6e8ec" font-size="21" font-weight="650">${f(pct,1)}%</text>
   <text x="66" y="80" text-anchor="middle" fill="#8b93a1" font-size="11">used</text></svg>`;
}
function render(s){
  last=s;
  document.getElementById("sub").textContent =
    "active model: " + (s.active_model||"?") + "  -  " + f((s.totals||{}).requests) +
    " requests across " + (s.sessions||[]).length + " sessions  -  updated " + (s.updated||"");
  document.getElementById("spend").innerHTML = spendCard(s.billing);
  document.getElementById("ocgo").innerHTML = ocgoCard(s.opencode_go);
  const list=s.sessions||[];
  const cur=list.find(x=>x.session===sel) || list[0];
  const p=document.getElementById("panel");
  if(!cur){
    // textContent, not innerHTML: the error carries file paths, which may contain "&" or "<".
    p.innerHTML='<div class="label"></div>';
    p.firstChild.textContent = s.error ? "Cannot read Qwen data: " + s.error : "No usage records yet.";
    if(s.error) p.firstChild.style.color = "var(--bad)";
    return;
  }
  p.innerHTML=`
   <div class="row">
     ${ring(cur.context_pct)}
     <div style="min-width:200px">
       <div class="label">Context capacity</div>
       <div class="big mono">${k(cur.context_used)} <span class="label">/ ${k(cur.context_window)}</span></div>
       <div class="label">${f(cur.context_available)} available &nbsp;·&nbsp; last reply ${f(cur.last_output)} tok</div>
       <div class="label" style="margin-top:6px"><span class="pill">${cur.model||"?"}</span></div>
     </div>
     <div style="flex:1;min-width:260px">
       <div class="grid2">
         <div class="box"><div class="label">Total tokens</div><div class="big mono">${k(cur.input+cur.output)}</div></div>
         <div class="box"><div class="label">${costLabel(cur)}</div><div class="big mono">${money(cur.cost,cur.priced)}</div></div>
         <div class="box"><div class="label">Input</div><div class="big mono">${k(cur.input)}</div></div>
         <div class="box"><div class="label">Output</div><div class="big mono">${k(cur.output)}</div></div>
       </div>
     </div>
   </div>
   <div class="sep"></div>
   <div class="label">Cache <b style="color:var(--fg)">${f(cur.cache_pct,0)}%</b>
     &nbsp;·&nbsp; read ${k(cur.cached)} &nbsp;·&nbsp; last request ${f(cur.last_cache_pct,0)}%
     &nbsp;·&nbsp; thinking tokens ${k(cur.thoughts)}</div>
   <div class="bar"><i style="width:${Math.min(100,cur.cache_pct)}%;background:var(--green)"></i></div>
   <div class="label" style="margin-top:10px">${cur.requests} requests
     &nbsp;·&nbsp; ${f(cur.latency_ms/1000,1)}s total API time
     ${cur.tools!=null?" &nbsp;·&nbsp; "+cur.tools+" tool calls":""}
     ${cur.status?" &nbsp;·&nbsp; "+cur.status:""}${cur.thinking?" &nbsp;·&nbsp; thinking "+cur.thinking:""}</div>
   ${cur.project?`<div class="label" style="margin-top:4px">${cur.project}</div>`:""}`;

  document.getElementById("tbl").innerHTML =
   `<tr><th>session</th><th>model</th><th class="right">context</th><th class="right">%</th>
    <th class="right">in</th><th class="right">out</th><th class="right">cache</th>
    <th class="right">req</th><th class="right">cost</th><th>last</th></tr>` +
   list.map(x=>`<tr class="clk ${x.session===cur.session?'sel':''}" data-id="${x.session}">
     <td class="mono">${x.session.slice(0,8)}</td>
     <td><span class="pill">${(x.model||"?").split("/").pop()}</span></td>
     <td class="mono right">${k(x.context_used)}/${k(x.context_window)}</td>
     <td class="mono right" style="color:${col(x.context_pct)}">${f(x.context_pct,1)}</td>
     <td class="mono right">${k(x.input)}</td><td class="mono right">${k(x.output)}</td>
     <td class="mono right">${f(x.cache_pct,0)}%</td>
     <td class="mono right">${x.requests}</td>
     <td class="mono right">${money(x.cost,x.priced)}</td>
     <td class="mono" style="color:var(--dim)">${(x.last||"").replace("T"," ").slice(5,16)}</td></tr>`).join("");
  document.querySelectorAll("#tbl tr.clk").forEach(tr=>
    tr.onclick=()=>{ sel=tr.dataset.id; render(last); });
}
async function tick(){ try{ render(await (await fetch("/api/stats")).json()); }catch(e){} }
tick(); setInterval(tick,2000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    mon = None
    # Who is actually calling. The injected in-app panel lives in an Electron
    # renderer whose console is awkward to read, so "is the script alive?"
    # is answered here instead: if the panel runs, a request shows up.
    callers = {}
    callers_lock = threading.Lock()

    def _note_caller(self):
        who = self.headers.get("Origin") or self.headers.get("Referer") or "(none)"
        ua = (self.headers.get("User-Agent") or "")[:70]
        with self.callers_lock:
            c = self.callers.setdefault(f"{who} | {ua}", {"count": 0, "last": None})
            c["count"] += 1
            c["last"] = time.strftime("%H:%M:%S")

    def do_GET(self):
        if self.path.startswith("/api/stats"):
            self._note_caller()
            snap = self.mon.get()
            with self.callers_lock:
                snap["callers"] = dict(self.callers)
            body, ctype = json.dumps(snap).encode(), "application/json"
        elif self.path in ("/", "/index.html"):
            body, ctype = PAGE.encode(), "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # The in-app panel is injected into Qwen Code Desktop's renderer, which
        # is a different origin (file:/app:), so it needs CORS to read this.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def log_message(self, *a):
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--qwen-dir", default=None)
    ap.add_argument("--craft-dir", default=None)
    ap.add_argument("--dscode-models", default=None)
    ap.add_argument("--port", type=int, default=8098)
    ap.add_argument("--no-billing", action="store_true",
                    help="do not query OpenRouter for billed cost / account spend")
    ap.add_argument("--publish", default=None,
                    help="also write a snapshot JSON here for the in-app panel "
                         "(default: Qwen Code Desktop 0.2.x "
                         "runtime/qwen-code/lib/web-shell/assets/ctx-stats.json, if installed)")
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()

    qwen, craft = args.qwen_dir, args.craft_dir     # explicit flags win, used as-is
    layout = "explicit" if (qwen or craft) else None

    if not qwen and not craft:
        # v0.0.x (Craft/Electron): per-user ~/.qwen + ~/.craft-agent/workspaces
        old_q = first_existing(candidates(".qwen"))
        old_c = first_existing(candidates(".craft-agent/workspaces"))
        if old_q and os.path.isdir(os.path.join(old_q, "usage")):
            qwen, craft, layout = old_q, old_c, "v0.0.x per-user"

    if not qwen:
        # v0.2.x (Alibaba/Tauri): data moved INTO the workspace folder, as
        # <workspace>/.qwen-home. The only place that names the workspace is
        # the daemon's own startup line, so read it from there.
        ws = daemon_workspace()
        if ws:
            qwen = os.path.join(ws, ".qwen-home")
            craft = os.path.dirname(ws)          # parent holds <workspace>/sessions
            layout = "v0.2.x workspace %s" % ws

    ds = args.dscode_models or first_existing(candidates(".dscode/models.json"))

    if not qwen:
        raise SystemExit(
            "no Qwen data found.\n"
            "  v0.0.x looks for ~/.qwen/usage\n"
            "  v0.2.x looks for 'workspace=' in "
            "AppData/Local/com.alibaba.qwen-code/logs/desktop-runtime.log\n"
            "  pass --qwen-dir <dir containing usage/> to point at it directly")

    mon = Monitor(qwen, craft, ds)

    billing_state = "off (--no-billing)" if args.no_billing else "off (no OpenRouter key found)"
    if not args.no_billing:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        try:
            import openrouter_billing as orb
        except ImportError:
            orb, billing_state = None, "off (openrouter_billing.py missing)"
        if orb is not None:
            key = orb.find_key(candidates(".claude/openrouter.key"))
            if key:
                mon.billing = orb.Billing(qwen, key)
                threading.Thread(target=mon.billing.loop, daemon=True).start()
                billing_state = "on (key from OPENROUTER_API_KEY or ~/.claude/openrouter.key)"
        try:
            import opencode_go_usage as ocg
        except ImportError:
            ocg = None
        if ocg is not None:
            def find_ockey():
                return ocg.find_key(candidates(".claude/opencodego.key"),
                                    env_files=[os.path.join(qwen, ".env")])
            ockey = find_ockey()
            catalog = first_existing(candidates(".cache/opencode/models.json"))
            if ockey:
                mon.opencode = ocg.OpenCodeGo(qwen, ockey, catalog or "", find_ockey)
                threading.Thread(target=mon.opencode.loop, daemon=True).start()
                billing_state += "; OpenCode Go usage on"

    pub = args.publish
    if not pub:
        assets = first_existing(candidates(
            "AppData/Local/Qwen Code Desktop/runtime/qwen-code/lib/web-shell/assets"))
        if assets:
            pub = os.path.join(assets, "ctx-stats.json")
    mon.publish_path = pub
    mon.refresh()
    mon.publish()
    threading.Thread(target=mon.loop, daemon=True).start()
    Handler.mon = mon
    print(f"qwen-monitor: http://127.0.0.1:{args.port}\n  layout  = {layout}\n"
          f"  qwen    = {qwen}\n  craft   = {craft}\n  prices  = {ds}\n"
          f"  publish = {pub}\n  billing = {billing_state}", flush=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()

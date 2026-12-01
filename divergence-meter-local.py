#!/usr/bin/env python3
"""Fully local DivergenceMeter: serves the website and its API on one port.

Stands in for the closed-source backend at divergence.nyarchlinux.moe.
Math follows the project README:
    d_i = Kd * Fa^40 / Im^10
    d(t) = d(t-1) - Im * eta * grad L,  L = 0.5 * (d - d_i)^2
Kd, eta and the Fa/Im mappings are calibration choices, not published values.

Stdlib only. Data stays in ./data/divergence.db.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
# Works both in the published repo (Website is next to this file) and in the
# older fetch-into-a-subfolder layout used before publishing.
ROOT = os.environ.get("DM_ROOT") or (
    HERE if os.path.isdir(os.path.join(HERE, "Website")) else os.path.join(HERE, "DivergenceMeter")
)
SITE = os.path.join(ROOT, "Website")
DB = os.path.join(HERE, "data", "divergence.db")
UPSTREAM = b"https://divergence.nyarchlinux.moe"

D0 = 1.048596          # Steins;Gate worldline, used until news arrives
KD = 1.0
ETA = 0.02
REFRESH = 900          # README: analysis every 15 minutes
UA = "DivergenceMeterLocal/1.0 (+local)"

FEEDS = [
    ("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml", 0.7),
    ("BBC Science", "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml", 0.6),
    ("Guardian World", "https://www.theguardian.com/world/rss", 0.7),
    ("Guardian Science", "https://www.theguardian.com/science/rss", 0.6),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml", 0.7),
    ("Phys.org", "https://phys.org/rss-feed/", 0.5),
    ("NASA", "https://www.nasa.gov/rss/dyn/breaking_news.rss", 0.5),
    ("NYT World", "https://rss.nytimes.com/services/xml/rss/nyt/World.xml", 0.7),
    ("NPR News", "https://feeds.npr.org/1001/rss.xml", 0.6),
]

# Attractor fields, as rendered by Website/news.js
FIELDS = {
    "ALPHA": "war conflict military nuclear army troops coup protest attack terrorism missile invasion sanction "
             "dictatorship surveillance censorship hostage strike",
    "BETA": "science research study discovery space quantum physics experiment satellite ai artificial intelligence "
            "technology climate energy telescope",
    "GAMMA": "economy market inflation trade tariff bank currency stocks shares oil jobs growth recession finance "
             "debt prices",
    "DELTA": "health disease virus outbreak vaccine medicine hospital drug cancer epidemic patients",
    "EPSILON": "election politics government president minister parliament law court senate vote policy party "
               "diplomat",
    "CHI": "earthquake flood fire hurricane storm disaster accident crash explosion volcano tsunami wildfire "
           "evacuation",
    "OMEGA": "sport football basketball tennis olympic celebrity film music art culture entertainment award "
             "festival",
}
KEYWORDS = {f: set(w.split()) for f, w in FIELDS.items()}
SEVERE = {"war", "nuclear", "killed", "death", "dead", "earthquake", "invasion", "pandemic", "attack",
          "crisis", "explosion", "missile", "hostage", "crash", "disaster"}

# Separate escalation counters; these do not feed the divergence update.
WAR_TERMS = set("war invasion invade troops missile airstrike offensive ceasefire conflict army artillery "
                "casualties mobilize military frontline shelling combat killed battle".split())
NUKE_TERMS = set("nuclear atomic uranium enrichment warhead icbm plutonium radiation reactor meltdown "
                 "fallout ballistic".split())
NUKE_PHRASES = ("nuclear weapon", "nuclear strike", "dirty bomb", "atomic bomb", "nuclear test")

SCHEMA = """
CREATE TABLE IF NOT EXISTS articles(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL, link TEXT NOT NULL UNIQUE, source TEXT,
    content TEXT, field TEXT, impact REAL, field_fit REAL,
    independent_divergence REAL, divergence TEXT, published TEXT, fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS history(ts TEXT, divergence REAL);
CREATE TABLE IF NOT EXISTS conflict_history(
    ts TEXT PRIMARY KEY, war REAL, nuclear REAL, sample_size INTEGER
);
"""


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB, timeout=10)
    c.execute("PRAGMA journal_mode=WAL")
    return c


def init_db() -> None:
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    with conn() as c:
        c.executescript(SCHEMA)


def get_d(c: sqlite3.Connection) -> float:
    row = c.execute("SELECT v FROM meta WHERE k='divergence'").fetchone()
    return float(row[0]) if row else D0


def strip_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def first(el: ET.Element, *names: str) -> str:
    for child in el:
        if local(child.tag) in names:
            if local(child.tag) == "link" and child.get("href"):
                return child.get("href", "")
            return (child.text or "").strip()
    return ""


def parse_feed(body: bytes) -> list[dict]:
    root = ET.fromstring(body)
    items = [e for e in root.iter() if local(e.tag) in ("item", "entry")]
    out = []
    for it in items[:40]:
        title = strip_html(first(it, "title"))
        link = first(it, "link", "id")
        summary = first(it, "description", "summary", "content", "encoded")
        raw_date = first(it, "pubDate", "published", "updated", "date")
        try:
            ts = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        except ValueError:
            try:
                ts = parsedate_to_datetime(raw_date)
            except (TypeError, ValueError):
                ts = datetime.now(timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if title and link:
            out.append({
                "title": title,
                "link": link,
                "content": strip_html(summary)[:1000],
                "published": ts.astimezone(timezone.utc).isoformat(timespec="seconds"),
            })
    return out


def fetch_feed(feed: tuple[str, str, float]) -> list[dict]:
    name, url, weight = feed
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            items = parse_feed(r.read())
        for it in items:
            it["source"], it["weight"] = name, weight
        return items
    except Exception as e:  # one dead feed must not stop the refresh
        log(f"feed failed: {name}: {e}")
        return []


def score(item: dict) -> tuple[str, float, float, float]:
    words = set(re.findall(r"[a-z]{3,}", f"{item['title']} {item['content']}".lower()))
    hits = {f: len(words & kws) for f, kws in KEYWORDS.items()}
    total = sum(hits.values())
    field = max(hits, key=hits.get) if total else "EPSILON"
    fit = hits[field] / total if total else 0.4
    severity = sum(1 for w in words if w in SEVERE) + len(words & set().union(*KEYWORDS.values())) // 3
    impact = min(0.95, max(0.15, 0.15 + 0.06 * severity + 0.05 * item["weight"]))
    fa = 0.90 + 0.09 * fit              # README maps Fa to attraction strength
    im = 0.85 + 0.15 * impact           # README maps Im to field disruption
    d_i = min(1.95, max(0.05, KD * (fa ** 40) / (im ** 10)))
    return field, impact, fit, d_i


def refresh() -> bool:
    items: list[dict] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for chunk in pool.map(fetch_feed, FEEDS):
            items.extend(chunk)
    if not items:
        log("no feed reachable; keeping cached data")
        return False

    with conn() as c:
        d = get_d(c)
        new = 0
        for it in items:
            field, impact, fit, d_i = score(it)
            cur = c.execute(
                "INSERT OR IGNORE INTO articles(title,link,source,content,field,impact,field_fit,"
                "independent_divergence,divergence,published,fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (it["title"], it["link"], it["source"], it["content"], field, impact, fit, d_i, "",
                 it["published"], datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
            if cur.rowcount != 1:
                continue
            new += 1
            # d(t) = d(t-1) - Im * eta * grad L, L = 0.5*(d - d_i)^2
            d = d - impact * ETA * (d - d_i)
            d = min(2.0, max(0.0, d))
            c.execute("UPDATE articles SET divergence=? WHERE id=?", (f"{d:.6f}", cur.lastrowid))
        if new:
            c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('divergence',?)", (str(d),))
            c.execute("INSERT INTO history(ts,divergence) VALUES(?,?)",
                      (datetime.now(timezone.utc).isoformat(timespec="seconds"), d))
        c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('last_refresh',?)",
                  (datetime.now(timezone.utc).isoformat(timespec="seconds"),))
        log(f"{new} new articles, worldline {d:.6f}")
    try:
        save_conflict()
    except Exception as e:
        log(f"conflict snapshot failed: {e}")
    return True


def _x_label(ts: str) -> str:
    return html.escape(ts[5:16].replace("T", " ")) if len(ts) >= 16 else html.escape(ts)


def _chart(ts, series, height, lo, hi, ticks=4, refs=(), fmt="{:.4f}"):
    W, H, L, R, T, B = 900, height, 62, 22, 26, 30
    n = len(ts)
    span = (hi - lo) or 1.0

    def x(i):
        return L + (i * (W - L - R) / (n - 1) if n > 1 else (W - L - R) / 2)

    def y(v):
        return T + (1 - (v - lo) / span) * (H - T - B)

    out = [f'<svg viewBox="0 0 {W} {H}" width="100%" height="{H}" xmlns="http://www.w3.org/2000/svg">',
           '<style>.g{stroke:#222;stroke-width:1}.l{fill:#777;font:11px monospace}'
           '.h{fill:#999;font:10px monospace}.v{fill:#eee;font:13px monospace}</style>']
    for k in range(ticks + 1):
        v = lo + span * k / ticks
        yy = y(v)
        out.append(f'<line class="g" x1="{L}" y1="{yy:.1f}" x2="{W - R}" y2="{yy:.1f}"/>')
        out.append(f'<text class="l" x="{L - 8}" y="{yy + 4:.1f}" text-anchor="end">{fmt.format(v)}</text>')
    step = max(1, (n - 1) // 5) if n > 1 else 1
    for i in range(0, n, step):
        out.append(f'<text class="l" x="{x(i):.1f}" y="{H - B + 16}" text-anchor="middle">{_x_label(ts[i])}</text>')

    for rv, lab in refs:
        if lo < rv < hi:
            yy = y(rv)
            out.append(f'<line x1="{L}" y1="{yy:.1f}" x2="{W - R}" y2="{yy:.1f}" '
                       'stroke="#666" stroke-dasharray="4 4"/>')
            out.append(f'<text class="h" x="{W - R}" y="{yy - 4:.1f}" text-anchor="end">{lab}</text>')

    for s in series:
        vals = s["values"]
        pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
        out.append(f'<polyline fill="none" stroke="{s["color"]}" stroke-width="2" points="{pts}"/>')
        if vals:
            out.append(f'<circle cx="{x(len(vals) - 1):.1f}" cy="{y(vals[-1]):.1f}" r="3.5" '
                       f'fill="{s["color"]}"/>')
            out.append(f'<text class="v" x="{x(len(vals) - 1):.1f}" y="{y(vals[-1]) - 8:.1f}" '
                       f'text-anchor="end">{fmt.format(vals[-1])}</text>')
        if n <= 400:  # hover values without a JS dependency
            for i, v in enumerate(vals):
                out.append(f'<circle cx="{x(i):.1f}" cy="{y(v):.1f}" r="6" fill="transparent">'
                           f'<title>{html.escape(ts[i])} - {fmt.format(v)}</title></circle>')
    out.append("</svg>")
    return "".join(out)


def plot_html(div_rows, risk_rows) -> str:
    style = (
        "<style>body{margin:0;background:transparent;color:#ccc;font:12px monospace}"
        ".wrap{padding:8px 4px 0}.hd{display:flex;justify-content:space-between;align-items:baseline;"
        "gap:12px;margin:0 8px 4px;flex-wrap:wrap}.hd h3{margin:0;color:#ffb84d;font:13px monospace;"
        "letter-spacing:1px}.st{color:#888;font:11px monospace}.lg{display:flex;gap:16px;"
        "margin:2px 8px 0;font:11px monospace}.dot{display:inline-block;width:8px;height:8px;"
        "border-radius:50%;margin-right:5px}</style>"
    )
    parts = ["<html><head>", style, "</head><body>"]

    if div_rows:
        ts = [r[0] for r in div_rows]
        vals = [r[1] for r in div_rows]
        lo, hi = min(vals), max(vals)
        pad = max(0.02, (hi - lo) * 0.25)
        lo, hi = max(0.0, lo - pad), min(2.0, hi + pad)
        if hi - lo < 0.15:
            mid = (hi + lo) / 2
            lo, hi = max(0.0, mid - .075), min(2.0, mid + .075)
        # keep the meaningful worldlines visible when the data is near them
        for ref in (1.048596, 1.0):
            if min(abs(ref - lo), abs(ref - hi)) < 0.15:
                lo, hi = max(0.0, min(lo, ref - 0.02)), min(2.0, max(hi, ref + 0.02))
        delta = vals[-1] - vals[0]
        parts += [
            "<div class=wrap><div class=hd><h3>WORLDLINE DIVERGENCE</h3>",
            f"<span class=st>now {vals[-1]:.6f} &#183; delta {delta:+.6f} &#183; "
            f"range {min(vals):.6f}&ndash;{max(vals):.6f} &#183; {len(vals)} samples</span></div>",
            _chart(ts, [{"color": "#ffb84d", "values": vals}], 300, lo, hi,
                   refs=((1.048596, "Steins;Gate 1.048596"), (1.0, "alpha / beta boundary"))),
            "</div>",
        ]
    else:
        parts.append("<div class=wrap><div class=hd><h3>WORLDLINE DIVERGENCE</h3></div>"
                     "<div class=st style='margin:8px'>Collecting worldline history...</div></div>")

    if len(risk_rows) >= 2:
        ts = [r[0] for r in risk_rows]
        war = [r[1] for r in risk_rows]
        nuc = [r[2] for r in risk_rows]
        hi = min(1.0, max(0.15, max(war + nuc) * 1.2))
        parts += [
            "<div class=wrap><div class=hd><h3>CONFLICT RISK</h3>",
            f"<span class=st>war {war[-1] * 100:.0f}% &#183; nuclear {nuc[-1] * 100:.0f}% "
            f"&#183; {len(ts)} samples</span></div>",
            '<div class=lg><span><span class=dot style="background:#f08a3c"></span>WAR</span>'
            '<span><span class=dot style="background:#e05a4f"></span>NUCLEAR WAR</span></div>',
            _chart(ts, [{"color": "#f08a3c", "values": war},
                        {"color": "#e05a4f", "values": nuc}], 200, 0.0, hi, fmt="{:.0%}"),
            "</div>",
        ]
    parts.append("</body></html>")
    return "".join(parts)

def _hits(text: str, terms: set[str]) -> int:
    n = len(set(re.findall(r"[a-z]{3,}", text)) & terms)
    return n + sum(1 for p in NUKE_PHRASES if p in text)


STOPWORDS = set("the a an of to in for on and or with at by from as is are was were be been it its this "
                "that after before over under amid into says said new will can could may not has have had".split())


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in STOPWORDS}


def _same_story(a: set[str], b: set[str]) -> bool:
    return len(a & b) / max(1, len(a | b)) >= 0.45


def _clusters(items: list[dict]) -> list[list[dict]]:
    """Group near-duplicate stories so one event is not counted once per outlet."""
    groups: list[tuple[set[str], list[dict]]] = []
    for item in items:
        for tokens, members in groups:
            if _same_story(item["tokens"], tokens):
                tokens |= item["tokens"]
                members.append(item)
                break
        else:
            groups.append((set(item["tokens"]), [item]))
    return [members for _, members in groups]


def _drivers(items: list[dict], terms: set[str]) -> tuple[float, int, list[dict]]:
    total, drivers = 0.0, []
    for members in _clusters(items):
        hits = max(min(_hits(m["text"], terms), 3) for m in members)
        if not hits:
            continue
        top = max(members, key=lambda m: (m["impact"], m["published"]))
        total += hits * top["impact"]
        drivers.append({
            "title": top["title"], "source": top["source"], "link": top["link"],
            "published": top["published"], "impact": round(top["impact"], 3),
            "matches": hits, "outlets": len(members),
        })
    drivers.sort(key=lambda d: d["matches"] * d["impact"], reverse=True)
    return total, len(drivers), drivers[:5]


def conflict(at: datetime | None = None) -> dict:
    """Escalation risk for conventional and nuclear war from the cached news."""
    now = at or datetime.now(timezone.utc)
    with conn() as c:
        rows = c.execute("SELECT title,content,published,impact,source,link FROM articles").fetchall()
        last = c.execute("SELECT v FROM meta WHERE k='last_refresh'").fetchone()
    recent, prev = [], []
    for title, content, published, impact, source, link in rows:
        try:
            age = (now - datetime.fromisoformat(published)).total_seconds() / 86400
        except (TypeError, ValueError):
            age = 3.0
        if age < 0 and at is not None:  # no future headlines in a historical snapshot
            continue
        item = {
            "title": title, "source": source or "", "link": link or "",
            "published": published, "impact": impact or 0.5,
            "text": f"{title} {content or ''}".lower(),
            "tokens": _tokens(title),
        }
        if age <= 7:
            recent.append(item)
        elif age <= 14:
            prev.append(item)

    out = {"sample_size": len(recent),
           "data_updated": last[0] if last else None,
           "updated": now.isoformat(timespec="seconds")}
    for key, terms in (("war", WAR_TERMS), ("nuclear", NUKE_TERMS)):
        a, signals, drivers = _drivers(recent, terms)
        b, _, _ = _drivers(prev, terms)
        risk = min(0.99, 0.03 + a / (a + 12))
        trend = "rising" if a > 1.5 * b + 0.5 else "falling" if a < 0.6 * b else "steady"
        out[key] = {
            "risk": round(risk, 3),
            "percent": round(risk * 100),
            "level": "LOW" if risk < .10 else "GUARDED" if risk < .25 else "ELEVATED"
                     if risk < .50 else "HIGH" if risk < .75 else "SEVERE",
            "window_days": 30 if risk >= .50 else 90 if risk >= .25 else 180 if risk >= .12 else 365,
            "trend": trend,
            "signals": signals,
            "drivers": drivers,
        }
    return out


def save_conflict() -> None:
    c = conflict()
    with conn() as db:
        db.execute("INSERT OR REPLACE INTO conflict_history(ts,war,nuclear,sample_size) VALUES(?,?,?,?)",
                   (c["updated"], c["war"]["risk"], c["nuclear"]["risk"], c["sample_size"]))


def backfill_conflict(days: int = 14) -> None:
    """One daily point per day with data, so the sparkline is not empty on first run."""
    with conn() as db:
        if db.execute("SELECT COUNT(*) FROM conflict_history").fetchone()[0] >= 3:
            return
    now = datetime.now(timezone.utc)
    for d in range(days, 0, -1):
        at = (now - timedelta(days=d)).replace(hour=9, minute=0, second=0, microsecond=0)
        c = conflict(at)
        if c["sample_size"] < 5:
            continue
        with conn() as db:
            db.execute("INSERT OR REPLACE INTO conflict_history(ts,war,nuclear,sample_size) VALUES(?,?,?,?)",
                       (at.isoformat(timespec="seconds"), c["war"]["risk"], c["nuclear"]["risk"],
                        c["sample_size"]))


CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "application/javascript", ".css": "text/css",
    ".png": "image/png", ".gif": "image/gif", ".jpg": "image/jpeg", ".mp3": "audio/mpeg",
    ".svg": "image/svg+xml", ".ico": "image/x-icon",
}

# Injected into index.html/lite.html so the upstream files stay untouched.
CONFLICT_JS = r"""
(function () {
  if (document.getElementById('conflict-monitor')) return;
  if (!document.getElementById('conflict-style')) {
    var st = document.createElement('style');
    st.id = 'conflict-style';
    st.textContent = '@keyframes dmpulse{50%{opacity:.2}}' +
      '#conflict-monitor summary{list-style:none;cursor:pointer}' +
      '#conflict-monitor summary::-webkit-details-marker{display:none}';
    document.head.appendChild(st);
  }
  var box = document.createElement('div');
  box.id = 'conflict-monitor';
  box.style.cssText = 'position:fixed;left:16px;bottom:16px;z-index:9999;width:250px;padding:12px 14px;' +
    'max-height:70vh;overflow:auto;' +
    'background:rgba(8,8,8,.93);border:1px solid #3a3a3a;border-left:3px solid #e8b23a;' +
    'font:11px/1.6 ui-monospace,monospace;color:#cfcfcf;box-shadow:0 6px 24px #000a';
  document.body.appendChild(box);
  var arrow = { rising: '\u25B2', falling: '\u25BC', steady: '\u25AC' };
  var labels = { war: 'WAR', nuclear: 'NUCLEAR WAR' };
  var colors = { war: '#e8b23a', nuclear: '#e05a4f' };
  var last = '';
  var lastData = null;
  var collapsed = false;
  box.addEventListener('click', function (e) {
    if (e.target.closest('#cm-head')) {
      collapsed = !collapsed;
      if (lastData) render(lastData);
    }
  });

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function spark(history, key, color) {
    var vals = (history || []).map(function (p) { return p[key]; });
    if (vals.length < 2) {
      return '<div style="color:#3a3a3a;font-size:10px;margin-top:6px">history building</div>';
    }
    var w = 222, h = 26;
    var pts = vals.map(function (v, i) {
      return (i * w / (vals.length - 1)).toFixed(1) + ',' + (h - v * h).toFixed(1);
    }).join(' ');
    return '<svg width="' + w + '" height="' + h + '" style="display:block;margin-top:6px">' +
      '<polyline fill="none" stroke="' + color + '" stroke-width="1.5" points="' + pts + '"/></svg>';
  }

  function evidence(d) {
    if (!d.drivers || !d.drivers.length) return '<div style="color:#444">no matching headlines</div>';
    return d.drivers.map(function (x) {
      return '<div style="margin-top:6px;padding-top:6px;border-top:1px solid #1c1c1c">' +
        '<div style="color:#bbb">' + esc(x.title) + '</div>' +
        '<div style="color:#666">' + esc(x.source) + ' \u00b7 ' + x.matches + ' hit' +
        (x.matches === 1 ? '' : 's') + ' \u00b7 ' + x.outlets + ' outlet' +
        (x.outlets === 1 ? '' : 's') + '</div></div>';
    }).join('');
  }

  function card(key, d, history) {
    var c = colors[key];
    return '<details style="margin-top:10px"><summary>' +
      '<div style="display:flex;justify-content:space-between;align-items:baseline">' +
      '<span style="letter-spacing:1px">' + labels[key] + '</span>' +
      '<span style="color:' + c + ';font-size:16px">' + d.percent + '%</span></div>' +
      '<div style="height:4px;background:#222;margin:4px 0">' +
      '<div style="height:4px;width:' + d.percent + '%;background:' + c + ';transition:width .6s"></div></div>' +
      '<div style="color:#888">' + d.level + ' \u00b7 next ~' + d.window_days + 'd \u00b7 ' +
      d.trend + ' ' + (arrow[d.trend] || '') + '</div>' +
      spark(history, key, c) +
      '<div style="color:#555;font-size:10px;margin-top:4px">' + (d.signals || 0) +
      ' stories \u00b7 click for evidence</div></summary>' +
      '<div style="margin-top:4px">' + evidence(d) + '</div></details>';
  }

  function head() {
    return '<div id="cm-head" style="display:flex;justify-content:space-between;align-items:center;cursor:pointer">' +
      '<span style="letter-spacing:2px;color:#e8b23a">CONFLICT MONITOR</span>' +
      '<span style="color:#e8b23a;font-size:10px">' +
      '<span style="display:inline-block;width:6px;height:6px;border-radius:50%;background:#e8b23a;' +
      'margin-right:5px;animation:dmpulse 2s infinite"></span>' +
      (collapsed ? '\u25B8' : '\u25BE') + ' LIVE</span></div>';
  }

  function render(d) {
    var when = d.data_updated ? new Date(d.data_updated).toLocaleTimeString() : 'waiting';
    box.innerHTML = head() + (collapsed ? '' :
      card('war', d.war, d.history) + card('nuclear', d.nuclear, d.history) +
      '<div style="margin-top:8px;color:#555">' + d.sample_size +
      ' headlines \u00b7 updated ' + when + '</div>');
  }

  function tick() {
    fetch('/api/conflict', { cache: 'no-store' }).then(function (r) {
      return r.json();
    }).then(function (d) {
      var sig = JSON.stringify([d.war.risk, d.nuclear.risk, d.data_updated, d.history]);
      if (sig === last) return;
      last = sig;
      lastData = d;
      render(d);
    }).catch(function () {
      box.innerHTML = '<div style="color:#e8b23a">CONFLICT MONITOR</div>' +
        '<div style="color:#888">waiting for local data</div>';
    });
  }
  tick();
  setInterval(tick, 15000);
})();
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "DivergenceMeterLocal"

    def log_message(self, fmt, *args):  # keep the console readable
        pass

    def send_body(self, body: bytes, ctype: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data, status: int = 200) -> None:
        self.send_body(json.dumps(data).encode(), "application/json", status)

    def do_GET(self) -> None:
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        try:
            if url.path == "/api/divergence":
                with conn() as c:
                    self.send_json({"divergence": f"{get_d(c):.6f}"})
            elif url.path == "/api/news":
                self.news(q)
            elif url.path == "/api/plot":
                with conn() as c:
                    rows = c.execute("SELECT ts, divergence FROM history ORDER BY rowid DESC LIMIT 300").fetchall()
                    risk = c.execute("SELECT ts, war, nuclear FROM conflict_history "
                                     "ORDER BY ts DESC LIMIT 80").fetchall()
                self.send_body(plot_html(rows[::-1], risk[::-1]).encode(), "text/html; charset=utf-8")
            elif url.path == "/api/conflict":
                data = conflict()
                with conn() as c:
                    data["history"] = [
                        {"ts": ts, "war": w, "nuclear": n}
                        for ts, w, n in c.execute(
                            "SELECT ts,war,nuclear FROM conflict_history ORDER BY ts DESC LIMIT 40"
                        ).fetchall()[::-1]
                    ]
                self.send_json(data)
            elif url.path == "/local-conflict.js":
                self.send_body(CONFLICT_JS.encode(), "application/javascript")
            else:
                self.static(url.path)
        except BrokenPipeError:
            pass
        except Exception as e:
            log(f"request failed {self.path}: {e}")
            self.send_json({"error": "internal error"}, 500)

    def news(self, q: dict) -> None:
        page = max(1, int(q.get("page", ["1"])[0] or 1))
        per_page = min(100, max(1, int(q.get("per_page", ["10"])[0] or 10)))
        where, args = [], []
        for key, op in (("min_impact", ">="), ("max_impact", "<=")):
            try:
                val = float(q[key][0])
            except (KeyError, ValueError, TypeError):
                continue
            where.append(f"impact {op} ?")
            args.append(val)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with conn() as c:
            total = c.execute(f"SELECT COUNT(*) FROM articles {clause}", args).fetchone()[0]
            rows = c.execute(
                "SELECT title,link,divergence,impact,content,independent_divergence,field,published,source "
                f"FROM articles {clause} ORDER BY id DESC LIMIT ? OFFSET ?",
                args + [per_page, (page - 1) * per_page]).fetchall()
        keys = ("title", "link", "divergence", "impact", "content", "independent_divergence",
                "field", "published", "source")
        articles = []
        for r in rows:
            a = dict(zip(keys, r))
            a["description"] = a["content"]
            articles.append(a)
        self.send_json({
            "articles": articles,
            "pagination": {"current_page": page, "per_page": per_page, "total_count": total,
                           "total_pages": max(1, -(-total // per_page))},
            "filters": {"min_impact": q.get("min_impact", [None])[0],
                        "max_impact": q.get("max_impact", [None])[0]},
        })

    def static(self, path: str) -> None:
        rel = urllib.parse.unquote(path)
        if rel in ("", "/"):
            rel = "/index.html"
        full = os.path.realpath(os.path.join(SITE, rel.lstrip("/")))
        if not full.startswith(os.path.realpath(SITE) + os.sep) or not os.path.isfile(full):
            self.send_body(b"not found", "text/plain", 404)
            return
        with open(full, "rb") as f:
            body = f.read()
        if full.endswith((".html", ".js")):
            body = body.replace(UPSTREAM, b"")  # same-origin API + local links
        if os.path.basename(full) in ("index.html", "lite.html"):
            body = body.replace(b"</body>", b'<script src="/local-conflict.js" defer></script></body>')
        ext = os.path.splitext(full)[1]
        self.send_body(body, CONTENT_TYPES.get(ext, "application/octet-stream"))


def self_test() -> None:
    a = _tokens("Kim Jong-un arrives in Beijing on armoured train for first state visit")
    b = _tokens("North Korean leader Kim Jong Un arrives in Beijing for his first state visit")
    c = _tokens("Earthquake strikes Chile coast")
    assert _same_story(a, b), "similar headlines must cluster"
    assert not _same_story(a, c), "unrelated headlines must not cluster"
    item = {"title": "x", "source": "s", "link": "", "published": "", "impact": 0.5,
            "text": "war attack troops", "tokens": _tokens("x")}
    total, signals, drivers = _drivers([item], WAR_TERMS)
    assert total > 0 and signals == 1 and drivers[0]["outlets"] == 1
    print("self-test ok")


def main() -> None:
    ap = argparse.ArgumentParser(description="Fully local DivergenceMeter")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    ap.add_argument("--bind", default=os.environ.get("BIND", "127.0.0.1"),
                    help="address to listen on (use 0.0.0.0 in a container)")
    ap.add_argument("--offline", action="store_true", help="serve cached data, skip RSS")
    ap.add_argument("--self-test", action="store_true", help="check clustering and scoring")
    args = ap.parse_args()

    if args.self_test:
        self_test()
        return

    if not os.path.isfile(os.path.join(SITE, "index.html")):
        sys.exit(f"website not found at {SITE}; run ./setup-divergence-meter.sh first")

    init_db()
    if not args.offline:
        refresh()  # first paint has data instead of an empty table
        backfill_conflict()

        def loop():
            while True:
                time.sleep(REFRESH)
                try:
                    refresh()
                except Exception as e:
                    log(f"refresh failed: {e}")

        threading.Thread(target=loop, daemon=True).start()

    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    log(f"local worldline meter: http://{args.bind}:{args.port}  (ctrl-c to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()

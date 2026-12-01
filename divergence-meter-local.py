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
import math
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
SCORING_VERSION = "3"  # bump when the risk formula changes; history is rebuilt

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
        refresh_doomsday()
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


# Escalation scoring. Weighted phrases instead of single keywords: "war" alone is
# ambiguous ("war on drugs"), while "airstrike" almost never is.
WAR_PATTERNS = (
    (3.0, r"\b(?:airstrikes?|air raids?|missile strikes?|drone strikes?|shelling|bombardment|"
          r"ground offensive|invasion|invaded|artillery)\b"),
    (2.5, r"\bwar\b"),
    (2.0, r"\b(?:battles?|front ?line|combat|clashes|firefight|ambush|siege)\b"),
    (1.5, r"\b(?:kill(?:ed|s|ing)?|dead|deaths|casualties|massacre|atrocit\w+|corpses?)\b"),
    (1.2, r"\b(?:troops|soldiers|military|army|deploy\w+|reinforc\w+|mobiliz\w+|conscription)\b"),
    (0.8, r"\b(?:threaten\w*|ultimatum|escalat\w+|retaliat\w+|warns?)\b"),
)
NUKE_PATTERNS = (
    (5.0, r"\b(?:nuclear (?:strike|attack|war|detonation|explosion|test)|atomic bomb|atom bomb|"
          r"dirty bomb|warhead detonat\w*)\b"),
    (2.5, r"\b(?:nuclear (?:weapons?|warheads?|arsenal|missiles?|submarines?|bombers?|program\w*)|"
          r"icbm|ballistic missiles?|uranium enrichment|plutonium|enrichment plant)\b"),
    (1.0, r"\b(?:nuclear (?:threat|risk|escalation|deal|talks|treaty|ban|deterren\w+|doctrine)|"
          r"doomsday clock)\b"),
    (0.5, r"\b(?:nuclear (?:power|energy|plant|reactor|waste|medicine|accident)|"
          r"reactor (?:meltdown|accident)|meltdown at)\b"),
)
# Alarming-looking phrases that are not escalation; removed before matching.
FALSE_ALARM = re.compile(
    r"\b(?:war on (?:drugs?|poverty|traffic|cancer)|trade war|price war|bidding war|culture war|"
    r"turf war|star wars|war of words|cold war|world war|post-?war|pre-?war|"
    r"drone (?:display|show|light show|racing)|"
    r"war (?:film|movie|game|museum|memorial|documentary|anniversary))\b")
# Contexts that report on conflict without being new escalation.
SOFT_CONTEXT = re.compile(
    r"\b(?:drills?|exercise|simulat\w+|rehears\w+|wargames?|war games?|tabletop|podcast|quiz|"
    r"explainer|opinion|editorial|review|documentary|film|movie|series|video game|book|"
    r"anniversary|ceremony|museum|memorial|spending|budget|procurement|arms deal|"
    r"defen[cs]e industry)\b")
DEESCALATION = re.compile(r"\b(?:ceasefire|truce|peace talks|armistice|de-?escalat\w+)\b")

# Satiation constants, one per counter: conflict vocabulary is far denser than
# nuclear vocabulary, so a shared scale would pin war at 99% or nuclear at 3%.
RISK_TAU = {"war": 140.0, "nuclear": 40.0}


def _item(title: str, content: str, published: str, impact: float,
          source: str = "", link: str = "") -> dict:
    return {
        "title": title, "source": source, "link": link, "published": published,
        "impact": impact or 0.5,
        "title_l": FALSE_ALARM.sub(" ", (title or "").lower()),
        "body_l": FALSE_ALARM.sub(" ", (content or "").lower()),
        "tokens": _tokens(title or ""),
    }


def _score_text(text: str, patterns) -> tuple[float, int]:
    score, matched = 0.0, 0
    for weight, rx in patterns:
        if re.search(rx, text):
            score += weight
            matched += 1
    return score, matched


def _story_score(item: dict, patterns) -> tuple[float, int]:
    """Headline counts more than body text; reportage context dampens the score."""
    ts, tm = _score_text(item["title_l"], patterns)
    bs, bm = _score_text(item["body_l"], patterns)
    score = ts * 1.5 + bs * 0.5
    matched = tm + bm
    if SOFT_CONTEXT.search(item["title_l"]):
        score *= 0.35
    if DEESCALATION.search(item["title_l"]):
        score *= 0.6
    return score, matched


def _drivers(items: list[dict], patterns) -> tuple[float, int, list[dict]]:
    total, drivers = 0.0, []
    for members in _clusters(items):
        scored = [(max(0.0, _story_score(m, patterns)[0]) * m["decay"], m) for m in members]
        best = max(scored, key=lambda s: s[0])
        if best[0] <= 0:
            continue
        outlets = len({m["source"] for m in members if m["source"]}) or 1
        # Independent outlets reporting the same event make the signal stronger.
        total += best[0] * (1 + 0.12 * math.log(outlets))
        top = best[1]
        drivers.append({
            "title": top["title"], "source": top["source"], "link": top["link"],
            "published": top["published"], "impact": round(top["impact"], 3),
            "matches": _story_score(top, patterns)[1], "outlets": outlets,
            "score": round(best[0], 2),
        })
    drivers.sort(key=lambda d: d["score"], reverse=True)
    return total, len(drivers), drivers[:5]


def conflict(at: datetime | None = None) -> dict:
    """Escalation risk for conventional and nuclear war from the cached news."""
    now = at or datetime.now(timezone.utc)
    with conn() as c:
        rows = c.execute("SELECT title,content,published,impact,source,link FROM articles").fetchall()
        last = c.execute("SELECT v FROM meta WHERE k='last_refresh'").fetchone()
    recent, prev = [], []
    for item in (_item(*r) for r in rows):
        try:
            age = (now - datetime.fromisoformat(item["published"])).total_seconds() / 86400
        except (TypeError, ValueError):
            age = 3.0
        if age < 0:
            continue  # no future headlines in a live or historical snapshot
        item["decay"] = math.exp(-age / 10)  # a week-old story matters half as much
        if age <= 7:
            recent.append(item)
        elif age <= 14:
            prev.append(item)

    out = {"sample_size": len(recent),
           "data_updated": last[0] if last else None,
           "updated": now.isoformat(timespec="seconds"),
           "doomsday": doomsday()}
    for key, patterns in (("war", WAR_PATTERNS), ("nuclear", NUKE_PATTERNS)):
        a, signals, drivers = _drivers(recent, patterns)
        b, _, _ = _drivers(prev, patterns)
        risk = 0.02 + 0.96 * (1 - math.exp(-a / RISK_TAU[key]))
        risk = min(0.99, max(0.02, risk))
        trend = "rising" if a > 1.5 * b + 3 else "falling" if a < 0.6 * b else "steady"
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


DOOMSDAY_URL = "https://thebulletin.org/doomsday-clock/current-time/"


def fetch_doomsday() -> dict | None:
    """Live 'seconds to midnight' from the Bulletin of the Atomic Scientists."""
    try:
        req = urllib.request.Request(DOOMSDAY_URL, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            page = r.read().decode("utf-8", "ignore")
    except Exception as e:
        log(f"doomsday clock fetch failed: {e}")
        return None
    m = re.search(r"It is (\d+)\s*(seconds?|minutes?)\s+to midnight", page, re.I)
    if not m:
        log("doomsday clock page changed; keeping cached value")
        return None
    seconds = int(m.group(1)) * (60 if m.group(2).lower().startswith("min") else 1)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    data = {"seconds": seconds, "label": f"{seconds}s to midnight", "fetched_at": now,
            "source": "Bulletin of the Atomic Scientists", "url": "https://thebulletin.org/doomsday-clock/"}
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('doomsday',?)", (json.dumps(data),))
    log(f"doomsday clock: {seconds}s to midnight")
    return data


def doomsday() -> dict | None:
    with conn() as c:
        row = c.execute("SELECT v FROM meta WHERE k='doomsday'").fetchone()
    try:
        return json.loads(row[0]) if row else None
    except (TypeError, ValueError):
        return None


def refresh_doomsday(max_age_hours: int = 6) -> None:
    cached = doomsday()
    try:
        age = (datetime.now(timezone.utc)
               - datetime.fromisoformat(cached["fetched_at"])).total_seconds() / 3600
    except (TypeError, KeyError, ValueError):
        age = 1e9
    if age >= max_age_hours:
        fetch_doomsday()


def save_conflict() -> None:
    c = conflict()
    with conn() as db:
        db.execute("INSERT OR REPLACE INTO conflict_history(ts,war,nuclear,sample_size) VALUES(?,?,?,?)",
                   (c["updated"], c["war"]["risk"], c["nuclear"]["risk"], c["sample_size"]))


def reset_conflict_history() -> None:
    """Values from an older formula are not comparable to live ones; drop them once."""
    with conn() as db:
        row = db.execute("SELECT v FROM meta WHERE k='scoring'").fetchone()
        if not row or row[0] != SCORING_VERSION:
            db.execute("DELETE FROM conflict_history")
            db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('scoring',?)", (SCORING_VERSION,))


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
        '<div style="color:#666">' + esc(x.source) + ' \u00b7 ' + x.matches + ' signal' +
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

  function doomsday(dd) {
    if (!dd || !dd.seconds) return '';
    var c = dd.seconds <= 90 ? '#e05a4f' : '#e8b23a';
    return '<div style="margin-top:10px;padding-top:8px;border-top:1px solid #2a2a2a">' +
      '<div style="display:flex;justify-content:space-between;align-items:baseline">' +
      '<span style="letter-spacing:1px">DOOMSDAY CLOCK</span>' +
      '<span style="color:' + c + ';font-size:16px">' + dd.seconds + 's</span></div>' +
      '<div style="color:#888">to midnight \u00b7 ' + esc(dd.source) + '</div></div>';
  }

  function render(d) {
    var when = d.data_updated ? new Date(d.data_updated).toLocaleTimeString() : 'waiting';
    box.innerHTML = head() + (collapsed ? '' :
      card('war', d.war, d.history) + card('nuclear', d.nuclear, d.history) +
      doomsday(d.doomsday) +
      '<div style="margin-top:8px;color:#555">' + d.sample_size +
      ' headlines \u00b7 updated ' + when + '</div>');
  }

  function tick() {
    fetch('/api/conflict', { cache: 'no-store' }).then(function (r) {
      return r.json();
    }).then(function (d) {
      var sig = JSON.stringify([d.war.risk, d.nuclear.risk, d.data_updated, d.history,
        d.doomsday && d.doomsday.seconds]);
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

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def story(title: str, body: str = "") -> dict:
        it = _item(title, body, now, 0.6, "Feed")
        it["decay"] = 1.0
        return it

    def score(title: str, patterns=WAR_PATTERNS) -> float:
        return _story_score(story(title), patterns)[0]

    assert score("Airstrike kills 12 in northern Gaza") > 5, "kinetic report must score"
    assert score("War on drugs escalates in the Philippines") < 2, "'war on drugs' is not war"
    assert score("Drone light display dazzles onlookers") == 0, "drone show is not a strike"
    assert score("Military drills simulate a beach landing") < \
        score("Military offensive captures the beach"), "drills must weigh less than fighting"
    assert score("Russia tests nuclear weapon", NUKE_PATTERNS) > \
        score("Nuclear power plant extends its life", NUKE_PATTERNS), "fuel is not a warhead"
    assert score("Talks aim to curb nuclear weapons", NUKE_PATTERNS) < \
        score("Nuclear strike destroys city", NUKE_PATTERNS), "diplomacy must not top an attack"

    total, signals, drivers = _drivers([story("Airstrike kills 12 in northern Gaza")], WAR_PATTERNS)
    assert total > 0 and signals == 1 and drivers[0]["outlets"] == 1, "driver summary must work"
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
        refresh_doomsday()
        reset_conflict_history()
        refresh()  # first paint has data instead of an empty table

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

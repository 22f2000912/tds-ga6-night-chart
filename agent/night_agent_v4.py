#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27", "playwright>=1.48", "pillow>=10", "numpy>=1.24"]
# ///
"""
night_agent_v4.py - TDS GA6 Q2 "The chart without a CSV" overnight agent (v4)

What it does
  1. Polls GA6's /night-chart-status every 30 s (same as the exam page).
  2. When a chart window opens, it opens the chart in headless Chromium, records
     everything (page HTML, network responses, chart-library objects, SVG/ARIA
     labels, tooltips) and builds candidate {date code -> revenue} tables.
  3. Writes report.json + README.md + extract.txt into this public repo,
     commits, pushes and submits the commit permalink to GA6.
  4. Reads the grader's "correct/total" reply. If not all values are right it
     tries the next candidate (retries are allowed while the window is open).

No secrets live in this file. Credentials come from ~/.tds-night-chart.env (Mac)
or the GA6_STATUS_URL repository secret (GitHub Actions).

Commands
  uv run agent/night_agent_v4.py install-browser   # once: download Chromium
  uv run agent/night_agent_v4.py status            # is a chart open? history?
  uv run agent/night_agent_v4.py test-publish      # check git push + public repo
  uv run agent/night_agent_v4.py watch             # loop all night (Mac)
  uv run agent/night_agent_v4.py once              # single check (GitHub Actions)
  uv run agent/night_agent_v4.py test-extract FILE # try extraction on a saved page

Optional fallback: set FALLBACK_CMD to a shell command (for example a headless
AI coding agent). It runs with RUN_DIR set to the folder holding the captured
page and must write RUN_DIR/agent_answer.json as
{"assignment": "...", "values": {"D01": 123, ...}}.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse

VERSION = "v4"
QID = "q-night-chart-server"
IST = timezone(timedelta(hours=5, minutes=30))


# ---------------------------------------------------------------- settings
def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


ENV_FILE = Path(os.environ.get("NIGHT_ENV_FILE", "~/.tds-night-chart.env")).expanduser()
_load_env_file(ENV_FILE)

RUNS_DIR = Path(os.environ.get("NIGHT_RUNS_DIR", "~/tds-night-chart-runs")).expanduser()
CODE_FULL = re.compile(os.environ.get("DATE_CODE_RE", r"D\d{1,4}"))       # whole-string match
CODE_TOKEN = re.compile(r"(?<![A-Za-z0-9])(" + CODE_FULL.pattern + r")(?![A-Za-z0-9])")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "30"))
MAX_SUBMITS_PER_WINDOW = int(os.environ.get("MAX_SUBMITS_PER_WINDOW", "6"))


class AuthError(Exception):
    pass


class Cfg:
    def __init__(self) -> None:
        s = os.environ.get("GA6_STATUS_URL", "").strip()
        if not s:
            sys.exit(f"GA6_STATUS_URL is not set. Put it in {ENV_FILE} (Mac) or the repo secret (Actions).")
        u = urlparse(s)
        q = parse_qs(u.query)
        self.base = f"{u.scheme}://{u.netloc}"
        self.email = q.get("email", [""])[0]
        self.sign = q.get("quizSign", [""])[0]
        if not self.email or not self.sign:
            sys.exit("GA6_STATUS_URL must contain email=... and quizSign=... (copy the full request URL).")
        default_repo = Path(__file__).resolve().parent.parent
        self.repo_dir = Path(os.environ.get("REPO_DIR", default_repo)).expanduser()

    def params(self) -> dict:
        return {"email": self.email, "quizSign": self.sign, "questionId": QID}

    def chart_url(self) -> str:
        return f"{self.base}/questionData?{urlencode(self.params())}"

    def redact(self, text: str) -> str:
        text = str(text)
        for secret in {self.email, self.sign, quote(self.email, safe=""), quote(self.sign, safe=""),
                       quote(self.email), quote(self.sign)}:
            if secret:
                text = text.replace(secret, "<redacted>")
        return text


CFG: Cfg | None = None


def log(msg: str) -> None:
    msg = CFG.redact(msg) if CFG else str(msg)
    line = f"[{datetime.now(IST):%Y-%m-%d %H:%M:%S} IST] {msg}"
    print(line, flush=True)
    try:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        with open(RUNS_DIR / "agent.log", "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- GA6 API
def get_status(c: Cfg) -> dict:
    import httpx
    r = httpx.get(f"{c.base}/night-chart-status", params=c.params(), timeout=30,
                  headers={"Cache-Control": "no-store"})
    if r.status_code in (401, 403):
        raise AuthError(f"status HTTP {r.status_code}: sign-in token rejected")
    r.raise_for_status()
    return r.json()


def submit(c: Cfg, permalink: str) -> dict:
    import httpx
    r = httpx.post(f"{c.base}/night-chart-submit", timeout=120,
                   json={"email": c.email, "quizSign": c.sign, "url": permalink})
    try:
        data = r.json()
    except ValueError:
        data = {"error": r.text[:300]}
    data["_http"] = r.status_code
    return data


def describe_status(st: dict) -> str:
    out = []
    if st.get("active"):
        dl = st.get("deadline")
        try:
            dl = datetime.fromisoformat(str(dl).replace("Z", "+00:00")).astimezone(IST).strftime("%d %b %H:%M:%S IST")
        except ValueError:
            pass
        out.append(f"OPEN now, deadline {dl}.")
    else:
        out.append("No chart open.")
    out.append(f"Best score: {st.get('score')}")
    for h in st.get("history") or []:
        out.append(f"  closed chart: type={h.get('type')} students={h.get('students')} perfect={h.get('perfect')} "
                   f"accuracy={h.get('accuracy')}% medianSeconds={h.get('medianSeconds')}")
    return "\n".join(out)


def deadline_left(st: dict) -> float:
    try:
        dl = datetime.fromisoformat(str(st.get("deadline")).replace("Z", "+00:00"))
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=timezone.utc)
        return (dl - datetime.now(timezone.utc)).total_seconds()
    except (TypeError, ValueError):
        return 3600.0


# ---------------------------------------------------------------- browser capture
PROBE_JS = r"""
() => {
  const S = (x) => {
    const seen = new WeakSet();
    const walk = (v, d) => {
      if (d > 9) return null;
      if (v === null || typeof v === 'number' || typeof v === 'string' || typeof v === 'boolean') return v;
      if (typeof v !== 'object') return null;
      if ((typeof Node !== 'undefined' && v instanceof Node) || v === window) return null;
      if (seen.has(v)) return null;
      seen.add(v);
      if (v instanceof Date) return v.toISOString();
      if (ArrayBuffer.isView(v)) return Array.from(v).slice(0, 5000);
      if (Array.isArray(v)) return v.slice(0, 5000).map(e => walk(e, d + 1));
      if (v instanceof Map) { const o = {}; for (const [k, e] of v) o[String(k)] = walk(e, d + 1); return o; }
      const o = {}; let n = 0;
      for (const k of Object.keys(v)) { if (n++ > 400) break; try { o[k] = walk(v[k], d + 1); } catch (e) {} }
      return o;
    };
    try { return walk(x, 0); } catch (e) { return null; }
  };
  const out = {libs: {}, globals: {}, d3: [], strings: [], scripts: [], text: ''};
  const lib = (name, f) => { try { const v = f(); if (v) out.libs[name] = S(v); } catch (e) { out.libs[name + '_error'] = String(e); } };
  const canv = [...document.querySelectorAll('canvas')];
  lib('chartjs', () => window.Chart && [
      ...(Chart.instances ? Object.values(Chart.instances) : []),
      ...(Chart.getChart ? canv.map(c => Chart.getChart(c)).filter(Boolean) : [])
    ].map(ch => ({labels: ch.data.labels, datasets: ch.data.datasets})));
  lib('chartjs_canvas_prop', () => canv.map(c => c.$chartjs || c.chart).filter(Boolean).map(ch => ch.data || ch));
  lib('echarts', () => window.echarts && [...document.querySelectorAll('div')]
      .map(el => echarts.getInstanceByDom(el)).filter(Boolean).map(i => i.getOption()));
  lib('plotly', () => [...document.querySelectorAll('.js-plotly-plot')].map(g => ({data: g.data, layout: g.layout})));
  lib('highcharts', () => window.Highcharts && Highcharts.charts.filter(Boolean).map(ch => ({
      categories: ch.xAxis.map(a => a.categories),
      series: ch.series.map(s => ({name: s.name, data: s.options.data, x: s.xData, y: s.yData, cats: s.points && s.points.map(p => p.category)}))})));
  lib('apex', () => window.Apex && Apex._chartInstances && Apex._chartInstances.map(i => i.chart.w.config));
  lib('vega', () => window.VEGA_DEBUG && window.VEGA_DEBUG.view && window.VEGA_DEBUG.view.getState({data: () => true, signals: () => false}));
  try {
    out.d3 = S([...document.querySelectorAll('*')].filter(n => n.__data__ !== undefined).slice(0, 5000).map(n => n.__data__));
  } catch (e) {}
  try {
    const ifr = document.createElement('iframe'); ifr.style.display = 'none'; document.body.appendChild(ifr);
    const base = new Set(Object.getOwnPropertyNames(ifr.contentWindow)); ifr.remove();
    for (const k of Object.getOwnPropertyNames(window)) {
      if (base.has(k)) continue;
      try {
        const v = window[k];
        if (v && typeof v === 'object') {
          const s = JSON.stringify(S(v));
          if (s && s.length < 5e6) out.globals[k] = JSON.parse(s);
        }
      } catch (e) {}
    }
  } catch (e) {}
  const strings = [];
  for (const el of document.querySelectorAll('*')) {
    for (const at of el.attributes) {
      if (/^(data-|aria-|title$|alt$)/.test(at.name) && at.value) strings.push(at.value);
    }
    if (strings.length > 30000) break;
  }
  document.querySelectorAll('svg title, svg desc, svg text, [class*=tooltip], [role=tooltip], table td, table th, li')
    .forEach(n => { const t = (n.textContent || '').trim(); if (t && t.length < 300) strings.push(t); });
  // table rows as single strings (code and value in neighbouring cells)
  document.querySelectorAll('tr').forEach(tr => { const t = tr.innerText; if (t && t.length < 300) strings.push(t); });
  out.strings = strings;
  out.scripts = [...document.scripts].filter(s => !s.src).map(s => s.textContent);
  out.text = document.body ? document.body.innerText : '';
  return out;
}
"""

TOOLTIP_JS = r"""
() => [...document.querySelectorAll('[class*=tooltip], [role=tooltip], [id*=tooltip], .tippy-box, [class*=Tooltip]')]
  .filter(n => { const s = getComputedStyle(n); return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0'; })
  .map(n => n.innerText).filter(Boolean)
"""

MARKS_JS = r"""
() => [...document.querySelectorAll('svg rect, svg circle, svg path, svg [class*=bar], svg [class*=point], svg [class*=dot]')]
  .map(n => n.getBoundingClientRect())
  .filter(r => r.width > 0 && r.height > 0 && r.width < 400 && r.height < 900)
  .slice(0, 600)
  .map(r => [r.x + r.width / 2, r.y + Math.min(r.height / 2, 6)])
"""


async def capture(url: str, run_dir: Path, do_hover: bool = True) -> dict:
    from playwright.async_api import async_playwright

    run_dir.mkdir(parents=True, exist_ok=True)
    network: list[dict] = []
    pending: list[asyncio.Task] = []

    async def grab(resp):
        try:
            ct = resp.headers.get("content-type", "")
            if any(k in ct for k in ("json", "javascript", "text/", "csv", "octet")):
                body = await resp.text()
                network.append({"url": resp.url, "ct": ct, "status": resp.status, "body": body[:3_000_000]})
        except Exception:
            pass

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, executable_path=os.environ.get("CHROME_PATH") or None)
        page = await browser.new_page(viewport={"width": 1600, "height": 1000})
        page.on("response", lambda r: pending.append(asyncio.ensure_future(grab(r))))
        await page.goto(url, wait_until="networkidle", timeout=90_000)
        # Some questionData endpoints return JSON with a launch URL instead of a page.
        try:
            body = (await page.inner_text("body")).strip()
            if body.startswith("{"):
                j = json.loads(body)
                nxt = j.get("launch_url") or j.get("url") or j.get("chart_url")
                if nxt:
                    await page.goto(nxt, wait_until="networkidle", timeout=90_000)
        except Exception:
            pass
        await page.wait_for_timeout(4000)  # let animations settle

        frames = []
        for fr in page.frames:
            try:
                frames.append(await fr.evaluate(PROBE_JS))
            except Exception as e:
                frames.append({"error": str(e)})
        html = await page.content()
        try:
            await page.screenshot(path=str(run_dir / "chart.png"), full_page=True)
        except Exception:
            pass

        hover_texts: list[str] = []
        if do_hover:
            hover_texts = await hover_sweep(page)

        await asyncio.gather(*pending, return_exceptions=True)
        await browser.close()

    data = {"url": url, "html": html, "frames": frames, "network": network, "hover": hover_texts}
    return data


async def hover_sweep(page) -> list[str]:
    """Hover over every mark (SVG) and sweep across canvases; collect DOM tooltip text."""
    texts: list[str] = []
    seen: set[str] = set()

    async def read():
        try:
            for t in await page.evaluate(TOOLTIP_JS):
                if t not in seen:
                    seen.add(t)
                    texts.append(t)
        except Exception:
            pass

    t0 = time.time()
    try:
        points = await page.evaluate(MARKS_JS)
    except Exception:
        points = []
    try:
        for box in await page.evaluate("() => [...document.querySelectorAll('canvas')].map(c => { const r = c.getBoundingClientRect(); return [r.x, r.y, r.width, r.height]; })"):
            x0, y0, w, h = box
            if w < 50 or h < 50:
                continue
            for fy in (0.25, 0.5, 0.75, 0.92):
                for i in range(0, int(w), 4):
                    points.append([x0 + i, y0 + h * fy])
    except Exception:
        pass
    for x, y in points:
        if time.time() - t0 > 240:
            break
        try:
            await page.mouse.move(x, y)
            await page.wait_for_timeout(35)
            await read()
        except Exception:
            pass
    return texts


# ---------------------------------------------------------------- candidate building
def is_code(v) -> bool:
    return isinstance(v, str) and CODE_FULL.fullmatch(v.strip()) is not None


# ---------------------------------------------------------------- digit images (v3)
# The GA6 night chart shows exact revenue only as small PNG images of digits
# (data:image/png;base64,...). These templates are the pixel-font digits seen in
# the 17 Dec 2026 chart; each is "HxW:" + row-major bits (1 = ink).
DIGIT_TEMPLATES = {
    "0": "21x15:000111111111000000111111111000000111111111000111000000000111111000000000111111000000000111111000000111111111000000111111111000000111111111000111000111111000111000111111000111000111111111000000111111111000000111111111000000111111000000000111111000000000111111000000000111000111111111000000111111111000000111111111000",
    "1": "21x9:000111000000111000000111000111111000111111000111111000000111000000111000000111000000111000000111000000111000000111000000111000000111000000111000000111000000111000111111111111111111111111111",
    "2": "21x15:000111111111000000111111111000000111111111000111000000000111111000000000111111000000000111000000000000111000000000000111000000000000111000000000111000000000000111000000000000111000000000111000000000000111000000000000111000000000111000000000000111000000000000111000000000111111111111111111111111111111111111111111111",
    "3": "21x15:111111111111000111111111111000111111111111000000000000000111000000000000111000000000000111000000000000111000000000000111000000000000111000111111111000000111111111000000111111111000000000000000111000000000000111000000000000111000000000000111000000000000111000000000000111111111111111000111111111111000111111111111000",
    "4": "21x15:000000000111000000000000111000000000000111000000000111111000000000111111000000000111111000000111000111000000111000111000000111000111000111000000111000111000000111000111000000111000111111111111111111111111111111111111111111111000000000111000000000000111000000000000111000000000000111000000000000111000000000000111000",
    "5": "21x15:111111111111111111111111111111111111111111111111000000000000111000000000000111000000000000111000000000000111000000000000111000000000000111111111111000111111111111000111111111111000000000000000111000000000000111000000000000111000000000000111000000000000111000000000000111111111111111000111111111111000111111111111000",
    "6": "21x15:000111111111000000111111111000000111111111000111000000000000111000000000000111000000000000111000000000000111000000000000111000000000000111111111111000111111111111000111111111111000111000000000111111000000000111111000000000111111000000000111111000000000111111000000000111000111111111000000111111111000000111111111000",
    "7": "21x15:111111111111111111111111111111111111111111111000000000000111000000000000111000000000000111000000000111000000000000111000000000000111000000000111000000000000111000000000000111000000000111000000000000111000000000000111000000000000111000000000000111000000000000111000000000000111000000000000111000000000000111000000000",
    "8": "21x15:000111111111000000111111111000000111111111000111000000000111111000000000111111000000000111111000000000111111000000000111111000000000111000111111111000000111111111000000111111111000111000000000111111000000000111111000000000111111000000000111111000000000111111000000000111000111111111000000111111111000000111111111000",
    "9": "21x15:000111111111000000111111111000000111111111000111000000000111111000000000111111000000000111111000000000111111000000000111111000000000111000111111111111000111111111111000111111111111000000000000111000000000000111000000000000111000000000000111000000000000111000000000000111000111111111000000111111111000000111111111000"
    }

_TPL = None
_OCR_CACHE: dict = {}


def _templates():
    global _TPL
    if _TPL is None:
        import numpy as np
        _TPL = {}
        for ch, code in DIGIT_TEMPLATES.items():
            shape, bits = code.split(":")
            h, w = map(int, shape.split("x"))
            _TPL[ch] = np.array([b == "1" for b in bits], dtype=bool).reshape(h, w)
    return _TPL


def _segment(a):
    import numpy as np
    cols = a.any(axis=0)
    runs, start = [], None
    for x, c in enumerate(list(cols) + [False]):
        if c and start is None:
            start = x
        if not c and start is not None:
            runs.append((start, x))
            start = None
    out = []
    for x0, x1 in runs:
        g = a[:, x0:x1]
        rows = np.where(g.any(axis=1))[0]
        out.append(g[rows[0]:rows[-1] + 1])
    return out


def _tesseract(img) -> str | None:
    """Fallback OCR if the tesseract program is installed (GitHub Actions: apt-get install tesseract-ocr)."""
    import shutil, tempfile
    if not shutil.which("tesseract"):
        return None
    from PIL import Image
    big = img.convert("L").resize((img.width * 4, img.height * 4), Image.NEAREST)
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        big.save(f.name)
        r = subprocess.run(["tesseract", f.name, "stdout", "--psm", "7", "-c", "tessedit_char_whitelist=0123456789"],
                           capture_output=True, text=True, timeout=60)
    digits = re.sub(r"\D", "", r.stdout)
    return digits or None


def ocr_digits(data_uri: str):
    """Read a whole-number value from a data:image digit picture. Returns float or None."""
    if data_uri in _OCR_CACHE:
        return _OCR_CACHE[data_uri]
    val = None
    try:
        import base64, io
        import numpy as np
        from PIL import Image
        img = Image.open(io.BytesIO(base64.b64decode(data_uri.split(",", 1)[1])))
        img.load()
        g = np.array(img.convert("L"))
        a = g < (int(g.min()) + int(g.max())) / 2          # ink = darker half
        if a.mean() > 0.5:                                  # light-on-dark picture: invert
            a = ~a
        txt, ok = "", True
        for glyph in _segment(a):
            best, bd = None, 1e9
            for ch, t in _templates().items():
                gg = glyph
                if gg.shape != t.shape:
                    gg = np.array(Image.fromarray(gg.astype(np.uint8) * 255).resize((t.shape[1], t.shape[0]), Image.NEAREST)) > 127
                d = float((gg != t).mean())
                if d < bd:
                    best, bd = ch, d
            if bd > 0.12:
                ok = False
            txt += best or ""
        if not ok or not txt:
            txt = _tesseract(img) or ""
        val = float(txt) if txt else None
    except Exception as e:
        log(f"digit OCR failed: {e!r}")
    _OCR_CACHE[data_uri] = val
    return val


def as_num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, str):
        if v.startswith("data:image"):
            return ocr_digits(v)
        s = v.strip().replace(",", "").replace("$", "").replace("₹", "")
        try:
            return float(s)
        except ValueError:
            return None
    if isinstance(v, dict):  # {value: n} / {y: n}
        for k in ("value", "y", "v", "revenue", "amount"):
            if k in v and as_num(v[k]) is not None and not isinstance(v[k], dict):
                return as_num(v[k])
    return None


def num_list(v):
    if not isinstance(v, list) or len(v) < 2:
        return None
    out = [as_num(e) for e in v]
    return out if all(e is not None for e in out) else None


def code_list(v):
    if isinstance(v, list) and len(v) >= 2 and all(is_code(e) for e in v):
        return [e.strip() for e in v]
    return None


def whole(x: float) -> int:
    return int(math.floor(x + 0.5))


class Collector:
    PRIORITY = {"lib": 0, "script-json": 0, "network": 1, "globals": 2, "d3": 3, "js-arrays": 4, "strings": 5, "hover": 6, "text": 7, "fallback": 8}

    def __init__(self):
        self.items: list[dict] = []
        self.assignments: list[tuple[int, str, str]] = []

    def add(self, source: str, path: str, mapping: dict) -> None:
        m = {}
        for k, v in mapping.items():
            n = as_num(v)
            if n is not None and k not in m:
                m[k.strip()] = n
        if len(m) < 2:
            return
        self.items.append({"source": source, "path": path, "raw": m, "values": {k: whole(v) for k, v in m.items()}})

    def walk(self, obj, source: str, path: str = "$", depth: int = 0) -> None:
        if depth > 14:
            return
        if isinstance(obj, dict):
            # assignment id
            for k, v in obj.items():
                if re.search(r"assign", str(k), re.I) and isinstance(v, (str, int)) and str(v).strip():
                    self.assignments.append((self.PRIORITY.get(source, 9), str(v).strip(), f"{source}:{path}.{k}"))
            # {D01: 123, D02: 456}
            ck = {k: v for k, v in obj.items() if is_code(k)}
            if len(ck) >= 2:
                self.add(source, path, ck)
            # parallel arrays: a list of codes here, numeric lists here or below
            for k, v in obj.items():
                codes = code_list(v)
                if codes:
                    for npath, nums in self._numeric_lists(obj, path, 0):
                        if len(nums) == len(codes):
                            self.add(source, f"{path}.{k} x {npath}", dict(zip(codes, nums)))
            for k, v in obj.items():
                self.walk(v, source, f"{path}.{k}", depth + 1)
        elif isinstance(obj, list):
            # [{date: 'D01', revenue: 1}, ...]
            if len(obj) >= 2 and all(isinstance(e, dict) for e in obj):
                keys = set(obj[0].keys())
                for e in obj[1:]:
                    keys &= set(e.keys())
                code_keys = [k for k in keys if all(is_code(e[k]) for e in obj)]
                for ck_ in code_keys:
                    for nk in keys:
                        if nk != ck_ and all(as_num(e[nk]) is not None and not isinstance(e[nk], dict) for e in obj):
                            self.add(source, f"{path}[*].{nk}", {e[ck_].strip(): e[nk] for e in obj})
            # [['D01', 123], ...]
            if len(obj) >= 2 and all(isinstance(e, list) and len(e) >= 2 and is_code(e[0]) for e in obj):
                for j in range(1, min(len(e) for e in obj)):
                    if all(as_num(e[j]) is not None for e in obj):
                        self.add(source, f"{path}[*][{j}]", {e[0].strip(): e[j] for e in obj})
            for i, v in enumerate(obj[:5000]):
                self.walk(v, source, f"{path}[{i}]", depth + 1)

    def _numeric_lists(self, obj, path, depth):
        if depth > 5:
            return
        if isinstance(obj, dict):
            label = next((str(obj[n]) for n in ("label", "name", "id", "key", "title") if isinstance(obj.get(n), str)), "")
            for k, v in obj.items():
                nl = num_list(v)
                if nl:
                    yield f"{path}.{k}" + (f"<{label}>" if label else ""), nl
                elif isinstance(v, (dict, list)):
                    yield from self._numeric_lists(v, f"{path}.{k}", depth + 1)
        elif isinstance(obj, list):
            for i, v in enumerate(obj[:50]):
                if isinstance(v, (dict, list)):
                    yield from self._numeric_lists(v, f"{path}[{i}]", depth + 1)

    # --- text based
    def from_strings(self, strings: list[str], source: str) -> None:
        m: dict[str, float] = {}
        for s in strings:
            if not isinstance(s, str):
                continue
            for line in s.splitlines() if source == "text" else [s]:
                codes = CODE_TOKEN.findall(line)
                if len(set(codes)) != 1:
                    continue
                rest = CODE_TOKEN.sub(" ", line)
                rest = re.sub(r"\d{4}-\d{2}-\d{2}(T[\d:.]+Z?)?", " ", rest)
                money = re.findall(r"\$\s?(-?[\d,]+(?:\.\d+)?)", rest)
                nums = money or re.findall(r"-?\d[\d,]*(?:\.\d+)?", rest)
                vals = [as_num(n) for n in nums if as_num(n) is not None]
                if not vals:
                    continue
                v = vals[0] if money else max(vals, key=abs)
                m.setdefault(codes[0], v)
        if len(m) >= 2:
            self.add(source, "strings", m)

    def from_js_arrays(self, text: str, source: str = "js-arrays") -> None:
        if not text:
            return
        code_arrays = [re.findall(r"['\"]([^'\"]+)['\"]", a) for a in
                       re.findall(r"\[\s*(?:['\"][^'\"\]]{1,12}['\"]\s*,\s*)+['\"][^'\"\]]{1,12}['\"]\s*,?\s*\]", text)]
        code_arrays = [a for a in code_arrays if code_list(a)]
        num_arrays = [[float(x) for x in re.findall(r"-?\d+(?:\.\d+)?(?:e[+-]?\d+)?", a)] for a in
                      re.findall(r"\[\s*-?\d+(?:\.\d+)?(?:e[+-]?\d+)?(?:\s*,\s*-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)+\s*,?\s*\]", text)]
        for ci, codes in enumerate(code_arrays):
            for ni, nums in enumerate(num_arrays):
                if len(nums) == len(codes):
                    self.add(source, f"codes#{ci} x nums#{ni}", dict(zip(codes, nums)))

    def ranked(self) -> list[dict]:
        uniq: dict[str, dict] = {}
        for it in self.items:
            key = json.dumps(it["values"], sort_keys=True)
            if key not in uniq or self.PRIORITY[it["source"]] < self.PRIORITY[uniq[key]["source"]]:
                uniq[key] = it
        items = list(uniq.values())
        if not items:
            return []
        top = max(len(i["values"]) for i in items)

        def key(i):
            hint = 1 if re.search(r"rev|sales|amount|value|income|image|img|png", i["path"], re.I) else 0
            anti = 1 if re.search(r"cost|expense|profit|target|forecast|budget|prev|last|bucket|bin|rank|index|idx|pos|order|level", i["path"], re.I) else 0
            if max(i["values"].values(), default=0) < 1000:
                anti = 1          # tiny integers are bucket/position codes, not dollars
            return (-len(i["values"]), anti, -hint, self.PRIORITY[i["source"]])
        items.sort(key=key)
        # keep only candidates that cover (almost) all codes
        return [i for i in items if len(i["values"]) >= max(2, int(top * 0.9))]

    def assignment(self, text: str) -> str:
        env = os.environ.get("ASSIGNMENT_ID", "").strip()
        if env:
            return env
        if self.assignments:
            return sorted(self.assignments)[0][1]
        for pat in (r"(?i)assignment(?:\s*id)?\s*[:#=]\s*([A-Za-z0-9][A-Za-z0-9_\-]{2,})",
                    r"(?i)\bassignment\s+([A-Z0-9][A-Za-z0-9_\-]{3,})",
                    r"(?i)\b(?:chart|report)\s*id\s*[:#=]\s*([A-Za-z0-9][A-Za-z0-9_\-]{2,})",
                    r"\bID\s*[:#]\s*([A-Za-z0-9][A-Za-z0-9_\-]{3,})"):
            m = re.search(pat, text or "")
            if m:
                return m.group(1)
        return ""


def script_objects(text: str) -> list:
    """JSON-like object/array literals assigned in page scripts (e.g. const {type,points}={...};)."""
    out = []
    for m in re.finditer(r"=\s*(\{|\[)", text or ""):
        start = m.end() - 1
        depth, i, instr, esc = 0, start, None, False
        while i < len(text):
            c = text[i]
            if instr:
                if esc: esc = False
                elif c == "\\": esc = True
                elif c == instr: instr = None
            elif c in "\"'": instr = c
            elif c in "{[": depth += 1
            elif c in "}]":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        chunk = text[start:i + 1]
        if len(chunk) > 20:
            try:
                out.append(json.loads(chunk))
            except ValueError:
                pass
    for m in re.finditer(r"JSON\.parse\((['\"])(.*?)\1\)", text or "", re.S):
        try:
            out.append(json.loads(m.group(2).encode().decode("unicode_escape")))
        except Exception:
            pass
    return out


def analyse(data: dict) -> tuple[list[dict], str]:
    col = Collector()
    text_all = []
    for fr in data.get("frames", []):
        if not isinstance(fr, dict):
            continue
        for name, v in (fr.get("libs") or {}).items():
            if not name.endswith("_error"):
                col.walk(v, "lib", f"$.{name}")
        col.walk(fr.get("globals") or {}, "globals", "$")
        col.walk(fr.get("d3") or [], "d3", "$")
        col.from_strings(fr.get("strings") or [], "strings")
        for s in fr.get("scripts") or []:
            col.from_js_arrays(s)
            for obj in script_objects(s):
                col.walk(obj, "script-json", "$")
        col.from_strings([fr.get("text") or ""], "text")
        text_all.append(fr.get("text") or "")
    for n in data.get("network", []):
        body = n.get("body") or ""
        try:
            col.walk(json.loads(body), "network", "$")
        except ValueError:
            col.from_js_arrays(body)
            if "csv" in n.get("ct", "") or body.count(",") > 10:
                col.from_strings(body.splitlines(), "strings")
    col.from_js_arrays(data.get("html") or "")
    for obj in script_objects(data.get("html") or ""):
        col.walk(obj, "script-json", "$")
    col.from_strings(data.get("hover") or [], "hover")
    return col.ranked(), col.assignment("\n".join(text_all) + "\n" + (data.get("html") or ""))


def natural(k: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", k)]


# ---------------------------------------------------------------- git publishing
def git(c: Cfg, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=c.repo_dir, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()[:400]}")
    return r.stdout.strip()


def repo_slug(c: Cfg) -> str:
    if os.environ.get("GITHUB_REPOSITORY"):
        return os.environ["GITHUB_REPOSITORY"]
    url = git(c, "remote", "get-url", "origin")
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if not m:
        raise RuntimeError(f"origin is not a GitHub repo: {url}")
    return f"{m.group(1)}/{m.group(2)}"


README = """# TDS GA6 - The chart without a CSV

`report.json` was produced unattended by an agent (`agent/night_agent_{v}.py`).

- It polls the GA6 status endpoint every 30 seconds.
- When a chart opens it loads the chart in headless Chromium and reads the exact
  series values from the chart's own data (chart-library objects, network
  responses, SVG/ARIA labels, tooltips), rounds them to whole dollars and
  writes `report.json`.
- It commits, pushes and submits the commit permalink automatically.

See `extract.txt` for the full extraction script and how to reproduce.
No sign-in links, tokens or emails are stored in this repository.

Last run: {ts}  -  candidate source: `{src}`
"""

EXTRACT_HEAD = """TDS GA6 Q2 - The chart without a CSV - extraction script and agent instructions ({v})
=====================================================================================
How to reproduce
  1. Put your own GA6 status URL in ~/.tds-night-chart.env as GA6_STATUS_URL=...
     (copied from the browser's Network tab; never commit it).
  2. uv run agent/night_agent_{v}.py install-browser
  3. uv run agent/night_agent_{v}.py watch      (or the GitHub Actions workflow)
The agent opens the chart, reads the series data, builds candidate
{{date code -> whole-dollar revenue}} tables, publishes report.json and submits
its commit permalink. If the grader reports wrong values it tries the next
candidate while the window is open.

This run used candidate source: {src}

----------------------------------------------------------------- script
"""


def publish(c: Cfg, assignment: str, values: dict, src: str) -> str:
    git(c, "pull", "--rebase", "--autostash", "-q", check=False)
    report = {"assignment": assignment, "values": {k: values[k] for k in sorted(values, key=natural)}}
    (c.repo_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    (c.repo_dir / "README.md").write_text(README.format(v=VERSION, ts=ts, src=src))
    script = Path(__file__).read_text()
    (c.repo_dir / "extract.txt").write_text(EXTRACT_HEAD.format(v=VERSION, src=src) + script)
    # safety: never publish the email/token
    for f in ("report.json", "README.md", "extract.txt"):
        body = (c.repo_dir / f).read_text()
        if c.email in body or c.sign in body:
            raise RuntimeError(f"refusing to publish: {f} contains a secret")
    git(c, "add", "report.json", "README.md", "extract.txt")
    git(c, "commit", "--allow-empty", "-q", "-m", f"night chart report ({ts}, {src})")
    for attempt in range(4):
        r = subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=c.repo_dir, capture_output=True, text=True)
        if r.returncode == 0:
            break
        log(f"push failed ({r.stderr.strip()[:200]}); rebasing and retrying")
        git(c, "pull", "--rebase", "-q", check=False)
        time.sleep(3 * (attempt + 1))
    else:
        raise RuntimeError("git push failed 4 times")
    sha = git(c, "rev-parse", "HEAD")
    slug = repo_slug(c)
    wait_public(f"https://raw.githubusercontent.com/{slug}/{sha}/report.json")
    return f"https://github.com/{slug}/blob/{sha}/report.json"


def wait_public(raw_url: str) -> None:
    import httpx
    for _ in range(20):
        try:
            if httpx.get(raw_url, timeout=15).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(3)
    log(f"WARNING: {raw_url} is not publicly readable yet (is the repo public?)")


# ---------------------------------------------------------------- one window
def fallback(run_dir: Path) -> dict | None:
    cmd = os.environ.get("FALLBACK_CMD", "").strip()
    if not cmd:
        return None
    log("running FALLBACK_CMD")
    try:
        subprocess.run(cmd, shell=True, env={**os.environ, "RUN_DIR": str(run_dir)}, timeout=900)
        ans = json.loads((run_dir / "agent_answer.json").read_text())
        vals = {k: whole(float(v)) for k, v in ans.get("values", {}).items()}
        return {"source": "fallback", "path": "agent_answer.json", "values": vals, "assignment": ans.get("assignment", "")}
    except Exception as e:
        log(f"fallback failed: {e}")
        return None


def save_run(c: Cfg, run_dir: Path, data: dict, cands: list[dict], assignment: str) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "page.html").write_text(c.redact(data.get("html", "")))
    (run_dir / "capture.json").write_text(c.redact(json.dumps({k: v for k, v in data.items() if k != "html"}, indent=1)[:200_000_000]))
    (run_dir / "candidates.json").write_text(json.dumps({"assignment": assignment, "candidates": cands}, indent=1))


async def solve_window(c: Cfg, st: dict, dry: bool = False) -> bool:
    run_dir = RUNS_DIR / datetime.now(IST).strftime("run-%Y%m%d-%H%M%S")
    log(f"chart is OPEN - capturing into {run_dir}")
    data = await capture(c.chart_url(), run_dir)
    cands, assignment = analyse(data)
    save_run(c, run_dir, data, cands, assignment)
    log(f"assignment={assignment!r}; {len(cands)} candidate table(s): " +
        "; ".join(f"{i['source']}:{i['path']} ({len(i['values'])} codes)" for i in cands[:6]))
    if dry:
        for i in cands[:3]:
            log(json.dumps(i["values"])[:500])
        return False

    for cand in cands[:MAX_SUBMITS_PER_WINDOW]:
        if deadline_left(st) < 20:
            log("window about to close - stopping")
            return False
        status = await try_candidate(c, cand, assignment, st)
        if status == "full":
            return True
        if status == "error":          # grader never worked this window; nothing more to try
            return False
    fb = fallback(run_dir)
    if fb and deadline_left(st) > 20:
        return await try_candidate(c, fb, fb.get("assignment") or assignment, st) == "full"
    if not cands:
        log("NO candidates found. Captured page saved for inspection: " + str(run_dir))
    return False


def grade_status(res: dict) -> str:
    """'full' = all values right, 'graded' = grader scored it (some wrong), 'error' = grader did not score it."""
    correct, total = res.get("correct"), res.get("total")
    if isinstance(total, int) and total > 0 and isinstance(correct, int):
        return "full" if correct == total else "graded"
    return "error"


async def try_candidate(c: Cfg, cand: dict, assignment: str, st: dict) -> str:
    src = f"{cand['source']}:{cand['path']}"
    try:
        link = publish(c, assignment, cand["values"], src)
    except Exception as e:
        log(f"publish failed: {e}")
        return "publish_failed"
    while True:
        res = submit(c, link)
        status = grade_status(res)
        log(f"submitted {link} -> {status}: {json.dumps(res)[:400]}")
        if status != "error":
            return status
        # The grader itself failed (server bug, outage, rate limit). Our values were never checked,
        # so keep resubmitting the SAME permalink until the window is about to close.
        if deadline_left(st) < 150:
            log("grader still failing and the window is closing - giving up on this window")
            return "error"
        wait = int(os.environ.get("GRADER_RETRY_SECONDS", "120"))
        log(f"grader error (not a verdict on our values) - retrying the same permalink in {wait} s")
        time.sleep(wait)


# ---------------------------------------------------------------- commands
def cmd_status(c: Cfg, gh_output: bool) -> None:
    st = get_status(c)
    log(describe_status(st))
    if gh_output and os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"active={'true' if st.get('active') else 'false'}\n")
            f.write(f"full={'true' if float(st.get('score') or 0) >= 1 else 'false'}\n")


def cmd_once(c: Cfg, dry: bool) -> None:
    st = get_status(c)
    log(describe_status(st))
    if st.get("active"):
        ok = asyncio.run(solve_window(c, st, dry))
        log("FULL MARKS for this chart" if ok else "window attempt finished without full marks")


def cmd_watch(c: Cfg, keep_going: bool, max_minutes: float = 0) -> None:
    log(f"watching every {POLL_SECONDS}s" + (f" for up to {max_minutes:.0f} min" if max_minutes else " (Ctrl+C to stop)"))
    stop_at = time.time() + max_minutes * 60 if max_minutes else float("inf")
    attempts: dict[str, int] = {}
    solved: set[str] = set()
    last_heartbeat = 0.0
    while True:
        if time.time() > stop_at:
            log("time limit reached - handing over to the next run")
            return
        try:
            st = get_status(c)
        except AuthError as e:
            log(f"AUTH PROBLEM: {e}. Refresh GA6_STATUS_URL. Retrying in 5 min.")
            time.sleep(300)
            continue
        except Exception as e:
            log(f"status check failed: {e}")
            time.sleep(POLL_SECONDS)
            continue
        if time.time() - last_heartbeat > 1800:
            log("heartbeat: " + describe_status(st).splitlines()[0] + f" score={st.get('score')}")
            last_heartbeat = time.time()
        if float(st.get("score") or 0) >= 1 and not keep_going:
            log("Best score is already 1 - nothing left to win. Stopping.")
            return
        key = str(st.get("deadline"))
        if st.get("active") and key not in solved and attempts.get(key, 0) < 3:
            attempts[key] = attempts.get(key, 0) + 1
            try:
                if asyncio.run(solve_window(c, st)):
                    solved.add(key)
                    log("FULL MARKS for this chart")
            except Exception as e:
                log(f"window attempt crashed: {e!r}")
            continue
        time.sleep(POLL_SECONDS + random.uniform(0, 3))


def cmd_test_publish(c: Cfg) -> None:
    link = publish(c, "TEST-NOT-SUBMITTED", {"D00": 0, "D99": 0}, "test-publish")
    log(f"OK - pushed and publicly readable: {link}  (not submitted)")


def cmd_test_extract(path: str) -> None:
    p = Path(path).resolve()
    data = asyncio.run(capture(p.as_uri(), RUNS_DIR / "test-extract", do_hover=True))
    cands, assignment = analyse(data)
    print(json.dumps({"assignment": assignment, "candidates": cands[:5]}, indent=1))


def main() -> None:
    global CFG
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("install-browser")
    s = sub.add_parser("status")
    s.add_argument("--github-output", action="store_true")
    o = sub.add_parser("once")
    o.add_argument("--dry-run", action="store_true")
    w = sub.add_parser("watch")
    w.add_argument("--keep-going", action="store_true", help="keep watching after score reaches 1")
    w.add_argument("--max-minutes", type=float, default=0, help="stop after this many minutes (for GitHub Actions)")
    sub.add_parser("test-publish")
    t = sub.add_parser("test-extract")
    t.add_argument("file")
    a = ap.parse_args()

    if a.cmd == "install-browser":
        extra = ["--with-deps"] if os.environ.get("CI") else []
        sys.exit(subprocess.call([sys.executable, "-m", "playwright", "install", *extra, "chromium"]))
    if a.cmd == "test-extract":
        return cmd_test_extract(a.file)
    CFG = Cfg()
    if a.cmd == "status":
        cmd_status(CFG, a.github_output)
    elif a.cmd == "once":
        cmd_once(CFG, a.dry_run)
    elif a.cmd == "watch":
        cmd_watch(CFG, a.keep_going, a.max_minutes)
    elif a.cmd == "test-publish":
        cmd_test_publish(CFG)


if __name__ == "__main__":
    main()

"""
Chartink auto-download for Sector Atlas
=======================================
Every 15 minutes during NSE market hours (Mon–Fri 09:15 → 15:30 IST) it opens your Chartink
screener in a browser, clicks its CSV download, and saves the file as
    Copy - All Stock List_YYYYMMDD_HHMMSS.csv
in the CSV folder (default: Downloads\\ChartinkAuto). One more download at 16:05, and a NIGHT download
at 23:00 that has the day's settled data (official NSE close, full volumes – Chartink's 16:05–18:00 data
still shows last-traded prices for many small caps). The night file replaces that day's snapshot in
Sector Atlas. Outside those times it just waits. Change the night time with  --night 22:30

It also runs a tiny local web server on http://127.0.0.1:8765 so Sector Atlas (v259+) can pick
up each new file by itself: turn on "🔄 Auto CSV" in the Sector Atlas header.

FIRST-TIME SETUP (Windows, once):
    pip install playwright
    python -m playwright install chromium
    python chartink_autodownload.py --login     ← a browser opens: log in to Chartink, then close it
    python chartink_autodownload.py --test      ← one download now, to check everything works

DAILY USE:
    python chartink_autodownload.py             ← leave this window open (or use start_chartink_auto.bat)

Options:  --folder "D:\\Trading\\CSV"   --port 8765   --every 15   --show (see the browser while it works)
Holidays: put dates (YYYY-MM-DD, one per line) in nse_holidays.txt next to this script to skip them.
          A download identical to the previous one (market shut / data not updating) is also discarded.
"""
import argparse, datetime as dt, hashlib, json, re, sys, threading, time, traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import os
URL = os.environ.get("CHARTINK_URL", "https://chartink.com/screener/copy-all-stock-list-704")
STATE_FILE = None   # --state: a saved Chartink login (used on GitHub instead of the browser profile)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
HERE = Path(__file__).resolve().parent
PROFILE = HERE / "chartink_browser_profile"          # keeps your Chartink login between runs
STATE = {"latest": None, "saved_at": None, "rows": None, "last_error": None, "next_run": None, "status": "starting"}

def now(): return dt.datetime.now(IST)
def log(msg): print(f"[{now():%d-%b %H:%M:%S}] {msg}", flush=True)

# ── market schedule ─────────────────────────────────────────────────────────────
def holidays():
    f = HERE / "nse_holidays.txt"
    if not f.exists(): return set()
    return {l.strip() for l in f.read_text(encoding="utf-8").splitlines() if re.match(r"\d{4}-\d{2}-\d{2}", l.strip())}

SETTLED_AT = dt.time(23, 0)  # night: by now Chartink has the day's official NSE close and full volumes (change with --night HH:MM)

NIGHT_ONLY = False

def slots(day, every):
    """Download times for one trading day: 09:15 … 15:30 every 15 min, 16:05 close, and the night settled file."""
    if NIGHT_ONLY: return [(dt.datetime.combine(day, SETTLED_AT, IST), "settled")]
    out = []
    t = dt.datetime.combine(day, dt.time(9, 15), IST); end = dt.datetime.combine(day, dt.time(15, 30), IST); live = []
    while t <= end: live.append(t); t += dt.timedelta(minutes=every)
    if live[-1] != end: live.append(end)
    out += [(x, "live") for x in live]
    out.append((dt.datetime.combine(day, dt.time(16, 5), IST), "live"))
    out.append((dt.datetime.combine(day, SETTLED_AT, IST), "settled"))
    return out

def prev_trading_day(day):
    hol = holidays(); d = day - dt.timedelta(days=1)
    while d.weekday() >= 5 or d.isoformat() in hol: d -= dt.timedelta(days=1)
    return d

def next_slot(every, after):
    hol = holidays(); d = after.date()
    for _ in range(15):
        if d.weekday() < 5 and d.isoformat() not in hol:
            for s, kind in slots(d, every):
                if s > after: return s, kind
        d += dt.timedelta(days=1)
    return None, None

# ── download ────────────────────────────────────────────────────────────────────
def download(folder: Path, show=False, timeout_s=120, stamp=None):
    from playwright.sync_api import sync_playwright
    folder.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        if STATE_FILE:
            br = p.chromium.launch(headless=not show)
            ctx = br.new_context(storage_state=str(STATE_FILE) if Path(STATE_FILE).exists() else None,
                                 accept_downloads=True, viewport={"width": 1400, "height": 900})
        else:
            ctx = p.chromium.launch_persistent_context(str(PROFILE), headless=not show, accept_downloads=True,
                                                       viewport={"width": 1400, "height": 900})
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(URL, wait_until="domcontentloaded", timeout=timeout_s * 1000)
            # wait for the scan results to appear (the table fills in after the scan runs)
            try: page.wait_for_selector("table tbody tr", timeout=60000)
            except Exception: pass
            page.wait_for_timeout(3000)
            candidates = [
                lambda: page.get_by_role("button", name=re.compile(r"\bcsv\b", re.I)).first,
                lambda: page.get_by_role("link", name=re.compile(r"\bcsv\b", re.I)).first,
                lambda: page.locator("text=/download\\s*csv/i").first,
                lambda: page.locator("text=/^\\s*csv\\s*$/i").first,
                lambda: page.locator("[class*=csv], [title*=CSV i]").first,
            ]
            last = None
            for c in candidates:
                try:
                    btn = c()
                    if btn.count() == 0 or not btn.is_visible(): continue
                    with page.expect_download(timeout=90000) as dl:
                        btn.click()
                    d = dl.value
                    out = folder / f"Copy - All Stock List_{stamp or now().strftime('%Y%m%d_%H%M%S')}.csv"
                    d.save_as(str(out))
                    return out
                except Exception as e:
                    last = e
            shot = folder / f"_chartink_no_csv_button_{now():%Y%m%d_%H%M%S}.png"
            page.screenshot(path=str(shot), full_page=False)
            raise RuntimeError(f"Could not find/click the CSV button (screenshot: {shot.name}). "
                               f"If Chartink asks you to log in, run with --login once. Last error: {last}")
        finally:
            ctx.close()

def check_and_keep(path: Path, folder: Path):
    """Reject empty / unchanged files. Returns number of stock rows kept, or None if discarded."""
    txt = path.read_text(encoding="utf-8-sig", errors="replace")
    lines = [l for l in txt.splitlines() if l.strip()]
    if len(lines) < 50 or "Symbol" not in lines[0]:
        path.unlink(missing_ok=True); raise RuntimeError(f"Downloaded file looks wrong ({len(lines)} lines) – discarded")
    digest = hashlib.md5("\n".join(lines[1:]).encode()).hexdigest()
    hf = folder / "_last_hash.txt"
    if hf.exists() and hf.read_text().strip() == digest:
        path.unlink(missing_ok=True); log("   same data as the previous download (market shut or not updating) – discarded"); return None
    hf.write_text(digest)
    return len(lines) - 1

def run_once(folder, show, kind="live"):
    stamp = None
    if kind == "settled":
        log("⬇  night download – today's settled data (official close, full volumes) …")
    else:
        log("⬇  downloading from Chartink …")
    STATE["status"] = "downloading"
    out = download(folder, show, stamp=stamp)
    rows = check_and_keep(out, folder)
    if rows:
        STATE.update(latest=out.name, saved_at=now().isoformat(timespec="seconds"), rows=rows, last_error=None)
        log(f"✓  saved {out.name}  ({rows} stocks)")
        (folder / "latest.json").write_text(json.dumps({"latest": out.name, "saved_at": STATE["saved_at"], "rows": rows}))
    STATE["status"] = "ok"
    return out if rows else None

# ── local server for Sector Atlas ───────────────────────────────────────────────
def make_handler(folder: Path):
    class H(BaseHTTPRequestHandler):
        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Cache-Control", "no-store")
        def do_OPTIONS(self):
            self.send_response(204); self._cors()
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS"); self.send_header("Access-Control-Allow-Headers", "*"); self.end_headers()
        def do_GET(self):
            try:
                if self.path.startswith("/status"):
                    body = json.dumps(STATE).encode(); ctype = "application/json"
                elif self.path.startswith("/latest.csv") and STATE["latest"]:
                    body = (folder / STATE["latest"]).read_bytes(); ctype = "text/csv; charset=utf-8"
                else:
                    self.send_response(404); self._cors(); self.end_headers(); return
                self.send_response(200); self._cors(); self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            except Exception as e:
                self.send_response(500); self._cors(); self.end_headers(); self.wfile.write(str(e).encode())
        def log_message(self, *a): pass
    return H

def start_server(folder, port):
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(folder))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"🌐 Sector Atlas link ready on http://127.0.0.1:{port}  (turn on 🔄 Auto CSV in the app)")

def newest_existing(folder: Path):
    fs = sorted(folder.glob("Copy - All Stock List_*.csv"), key=lambda f: f.stat().st_mtime)
    if fs:
        f = fs[-1]; STATE.update(latest=f.name, saved_at=dt.datetime.fromtimestamp(f.stat().st_mtime, IST).isoformat(timespec="seconds"))

# ── main ────────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="Download the Chartink screener CSV every 15 min during market hours")
    ap.add_argument("--folder", default=str(Path.home() / "Downloads" / "ChartinkAuto"))
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--every", type=int, default=15, help="minutes between downloads (default 15)")
    ap.add_argument("--login", action="store_true", help="open a browser once so you can log in to Chartink")
    ap.add_argument("--test", action="store_true", help="download once now and exit")
    ap.add_argument("--show", action="store_true", help="show the browser while downloading")
    ap.add_argument("--night", default="23:00", help="time of the night settled download, HH:MM (default 23:00)")
    ap.add_argument("--night-only", action="store_true", help="skip the intraday downloads – only the night download")
    ap.add_argument("--once", action="store_true", help="download one file now (headless) and exit – used by the GitHub schedule")
    ap.add_argument("--state", help="file with a saved Chartink login (from --export-login) – used on GitHub")
    ap.add_argument("--export-login", metavar="FILE", help="save your Chartink login (from --login) to FILE for GitHub")
    a = ap.parse_args(); folder = Path(a.folder)
    global SETTLED_AT, NIGHT_ONLY, STATE_FILE
    NIGHT_ONLY = a.night_only; STATE_FILE = a.state
    try: hh, mm = map(int, a.night.split(":")); SETTLED_AT = dt.time(hh, mm)
    except Exception: print("--night must look like 23:00"); sys.exit(1)

    if a.login:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(str(PROFILE), headless=False, viewport={"width": 1400, "height": 900})
            pg = ctx.pages[0] if ctx.pages else ctx.new_page(); pg.goto("https://chartink.com/login")
            print("Log in to Chartink in the browser window, open your screener once to check, then CLOSE the browser.")
            try: pg.wait_for_event("close", timeout=0)
            except Exception: pass
            try: ctx.close()
            except Exception: pass
        print("Login saved."); return

    if a.export_login:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(str(PROFILE), headless=True)
            ctx.storage_state(path=a.export_login); ctx.close()
        print(f"Login saved to {a.export_login} – open it in Notepad, copy everything, and paste it into the GitHub secret CHARTINK_STATE.")
        return

    if a.once:
        if now().date().isoformat() in holidays(): print("holiday – nothing to do"); return
        try: out = run_once(folder, a.show, "settled"); print("OK:", out)
        except Exception as e: print("FAILED:", e); sys.exit(1)
        return

    if a.test:
        try: out = run_once(folder, True); print("OK:", out)
        except Exception as e: print("FAILED:", e); sys.exit(1)
        return

    newest_existing(folder); start_server(folder, a.port)
    log(f"📁 CSV folder: {folder}")
    while True:
        nxt, kind = next_slot(a.every, now())
        STATE["next_run"] = nxt.isoformat(timespec="minutes") if nxt else None; STATE["status"] = "waiting"
        log(f"⏳ next download {nxt:%a %d-%b %H:%M}" + ("  (night – settled data)" if kind == "settled" else ""))
        while now() < nxt: time.sleep(min(30, max(1, (nxt - now()).total_seconds())))
        for attempt in (1, 2, 3):
            try: run_once(folder, a.show, kind); break
            except Exception as e:
                STATE.update(last_error=str(e)[:300], status="error"); log(f"⚠  attempt {attempt} failed: {e}")
                if attempt < 3: time.sleep(60)
        # never run the same slot twice
        time.sleep(5)

if __name__ == "__main__":
    try: main()
    except KeyboardInterrupt: log("stopped")
    except Exception: traceback.print_exc(); input("Press Enter to close")

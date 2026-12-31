#!/usr/bin/env python3
"""
Smart Drainage weekly dashboard
===============================
Signs in to smartdrainagesystem.com with YOUR login, uses the site's own
"Export to CSV" button for every site on your account, keeps the history on this
computer, adds sensor readings from ZENTRA Cloud, past and projected
precipitation from Open-Meteo, and builds a dashboard of
graphs (dashboard.html).

First time:      python smart_drainage.py setup
Afterwards it runs by itself every week. You can also use:

  run                      fetch new data and rebuild the dashboard now
  run --from 2026-01-01    also fetch older data, back to that date
  run --show               same, but with the browser window visible
  report                   rebuild the dashboard without fetching
  schedule                 turn the weekly run on   (--day MON --time 07:00)
  unschedule               turn the weekly run off
  login                    save a new username / password
  zentra                   save the ZENTRA Cloud token, for the sensors at the sites
  forget                   delete the saved login and token
  cloud                    used by GitHub, not by you: update and write the public page

It only ever presses: Sign In, Data Export, Export to CSV, and it
reads the Status page of each site.
It never presses anything that changes a valve, a pump, a set point, a schedule
or a setting.
"""
import argparse, csv, getpass, io, json, os, re, shutil, sqlite3
import subprocess, sys, time, traceback, webbrowser
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

BASE = os.environ.get("SDS_BASE_URL", "https://smartdrainagesystem.com").rstrip("/")
HOME = Path(os.environ.get("SDS_HOME", Path.home() / "SmartDrainage"))
VENV = HOME / "venv"
SCRIPT = HOME / "smart_drainage.py"
DB = HOME / "readings.db"
CONFIG = HOME / "settings.json"
LOG = HOME / "log.txt"
DASHBOARD = HOME / "dashboard.html"
SERVICE = "smart-drainage-dashboard"
TASK = "SmartDrainageWeekly"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
PAST_DAYS = 92                        # how far back the forecast address goes; older days come from the archive
ZENTRA_URL = "https://zentracloud.com/api/v4/get_readings/"
ZENTRA_ROWS = 2000
ZENTRA_PAUSE = 61                     # ZENTRA Cloud answers about one request a minute for each logger
EXPORT_WAIT = 180                     # seconds to wait for one CSV
CLOUD = os.environ.get("SDS_CLOUD") == "1"       # running on GitHub, with the login and token in its secrets
WIN, MAC = os.name == "nt", sys.platform == "darwin"

DEFAULTS = {
    "first_run_days": 30,          # how far back the very first run goes
    "overlap_days": 2,             # re-fetch this much, so late readings are not missed
    "days_per_export": 31,         # longer periods are split into several exports
    "website_time_zone": "America/Chicago",    # the website shows its times in Central
    "display_time_zone": "America/New_York",   # the dashboard shows them in Eastern
    "counties": {                  # the sites to read, by site number on the website; add a line for a new site
        "1292": "Henry", "884": "Wayne", "918": "Hancock", "1240": "Defiance", "1252": "Hardin",
        "1288": "Defiance", "1298": "Allen", "1336": "Defiance", "1342": "Defiance",
        "1344": "Defiance", "1346": "Defiance", "1348": "Defiance"},
    # Inches from the field surface down to the bottom of each control structure, by site number.
    # Water height in the structure = this depth + the website's level (negative below the surface).
    "structure_depths": {
        "1292": 54, "884": 53.28, "918": 42, "1240": 39.72, "1252": 49.44, "1288": 52.8,
        "1298": 103.8, "1336": 46.8, "1342": 41.04, "1344": 60, "1346": 51.6, "1348": 48.84},
    # ZENTRA Cloud data loggers, by site number. The token is not kept here: run the "zentra" command.
    "loggers": {"1298": "z6-27971", "918": "z6-24520"},
    # Who to email about each site, by site number. These are examples: example.com addresses reach nobody.
    "farmers": {i: {"name": f"Example Farmer {n}", "email": f"farmer{n}@example.com"} for n, i in enumerate(
        ("1292", "884", "918", "1240", "1252", "1288", "1298", "1336", "1342", "1344", "1346", "1348"), 1)},
    "your_name": "Your Name",
    "your_email": "you@example.com",
    "dashboard_days": 180,         # how much history the dashboard shows
    "open_dashboard_after_run": True,
}


class Problem(Exception):
    """An error with a message meant for the person."""


class SignInProblem(Problem):
    """The website did not accept the login."""


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    if sys.stdout:                          # None when started without a window
        print(msg, flush=True)
    HOME.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def settings():
    s = dict(DEFAULTS)
    if CONFIG.exists():
        try:
            s.update(json.loads(CONFIG.read_text(encoding="utf-8")))
        except ValueError:
            raise Problem(f"{CONFIG} is not valid JSON. Fix it, or delete it to go back to the defaults.")
    # Loggers added in a newer copy of the tool are used too. To drop one, set its site to "" in settings.json.
    s["loggers"] = {k: v for k, v in {**DEFAULTS["loggers"], **(s["loggers"] or {})}.items() if v}
    return s


# --------------------------------------------------------------- installation

def venv_python(windowless=False):
    if WIN:
        return VENV / "Scripts" / ("pythonw.exe" if windowless else "python.exe")
    return VENV / "bin" / "python"


def in_venv():
    return Path(sys.prefix).resolve() == VENV.resolve()


def reexec(args):
    sys.exit(subprocess.call([str(venv_python()), str(SCRIPT), *args]))


def install():
    """Private Python environment in the SmartDrainage folder, so nothing else is affected."""
    HOME.mkdir(parents=True, exist_ok=True)
    if Path(__file__).resolve() != SCRIPT.resolve():
        shutil.copyfile(__file__, SCRIPT)
    if not CONFIG.exists():
        CONFIG.write_text(json.dumps(DEFAULTS, indent=2), encoding="utf-8")
    if not venv_python().exists():
        print("Setting up a private Python environment ...")
        subprocess.check_call([sys.executable, "-m", "venv", str(VENV)])
    print("Installing the packages it needs (playwright, keyring, tzdata) ...")
    subprocess.check_call([str(venv_python()), "-m", "pip", "install", "-q",
                           "--disable-pip-version-check", "playwright", "keyring", "tzdata"])
    print("Downloading the browser it uses (one time, may take a few minutes) ...")
    subprocess.check_call([str(venv_python()), "-m", "playwright", "install", "chromium"])


# ---------------------------------------------------------------- credentials

def save_login():
    """The login goes into the computer's own password store, never into a file."""
    import keyring
    print("\nYour smartdrainagesystem.com login. It is kept in this computer's password store")
    print("(Windows Credential Manager / macOS Keychain). The password stays hidden as you type.")
    user = input("Username or email: ").strip()
    pw = getpass.getpass("Password: ")
    if not user or not pw:
        raise Problem("Both the username and the password are needed.")
    keyring.set_password(SERVICE, "username", user)
    keyring.set_password(SERVICE, "password", pw)


def secret(name):
    v = os.environ.get(name, "").strip()
    if not v:
        raise Problem(f"The GitHub secret {name} is missing. Add it under Settings > Secrets and variables > Actions.")
    return v


def load_login():
    if CLOUD:
        return secret("SMART_DRAINAGE_USERNAME"), secret("SMART_DRAINAGE_PASSWORD")
    import keyring
    try:
        user = keyring.get_password(SERVICE, "username")
        pw = keyring.get_password(SERVICE, "password")
    except keyring.errors.KeyringError as e:
        raise Problem(f"This computer's password store could not be opened: {e}")
    if not user or not pw:
        raise Problem("No login is saved. Run:  python smart_drainage.py login")
    return user, pw


def save_token(optional=False):
    """The ZENTRA Cloud token goes into the computer's own password store too."""
    import keyring
    print("\nYour ZENTRA Cloud API token (in ZENTRA Cloud: API > Keys > Copy token). It stays hidden as you paste it.")
    token = getpass.getpass("Token" + (" (or just press Enter to skip the sensors)" if optional else "") + ": ").strip()
    token = re.sub(r"^token\s+", "", token, flags=re.I)
    if token:
        keyring.set_password(SERVICE, "zentra", token)
    elif not optional:
        raise Problem("No token was entered.")


def load_token():
    if CLOUD:
        return re.sub(r"^token\s+", "", secret("ZENTRA_TOKEN"), flags=re.I)
    import keyring
    try:
        return keyring.get_password(SERVICE, "zentra")
    except keyring.errors.KeyringError as e:
        raise Problem(f"This computer's password store could not be opened: {e}")


def forget_login():
    import keyring
    for k in ("username", "password", "zentra"):
        try:
            keyring.delete_password(SERVICE, k)
        except keyring.errors.PasswordDeleteError:
            pass
    print("The saved login and token were deleted.")


# ------------------------------------------------------------------- fetching

def asset_id(url):
    v = parse_qs(urlparse(url).query).get("id", [""])[0]
    return int(v) if v.isdigit() else None


def sign_in(page, user, pw):
    page.goto(f"{BASE}/Pages/Login.aspx?ReturnUrl=%2fDefault.aspx")
    if urlparse(page.url).netloc != urlparse(BASE).netloc:
        raise Problem(f"The login page moved to {urlparse(page.url).netloc}. Not signing in there.")
    page.get_by_role("textbox", name="Username or Email").fill(user)
    page.get_by_role("textbox", name="Password").fill(pw)
    page.get_by_role("button", name="Sign In").click()
    try:
        page.wait_for_url(lambda u: "login.aspx" not in u.lower(), timeout=45000)
    except Exception:
        # One try only: repeated wrong passwords can lock an account.
        raise SignInProblem("Sign-in to smartdrainagesystem.com failed. " + (
            "Check the two SMART_DRAINAGE secrets on GitHub." if CLOUD else
            "If your password changed, run:  python smart_drainage.py login"))


def open_export_tab(page):
    export = page.get_by_role("button", name="Export to CSV")
    for _ in range(3):
        if export.is_visible():
            return export
        try:
            page.get_by_role("link", name="Data Export", exact=True).click(timeout=20000)
            export.wait_for(state="visible", timeout=20000)
            page.wait_for_load_state("load")
        except Exception:
            pass
    raise Problem("The Data Export tab did not open. The website may have changed.")


def set_date(page, label, d):
    box = page.locator(f"xpath=//text()[contains(.,'{label}')]/following::input[not(@type='hidden')][1]").first
    box.click()
    box.fill(f"{d:%m/%d/%Y}")
    box.press("Tab")
    page.wait_for_timeout(300)
    got = box.input_value()
    if parse_date(got) != datetime(d.year, d.month, d.day):
        raise Problem(f"The {label} box did not accept {d} (it shows '{got}').")


def read_header(page):
    text = page.locator("body").inner_text()
    name = re.search(r"Agri Drain\s*:\s*(.+)", text)
    exp = re.search(r"Expiration Date:\s*(\d{1,2}/\d{1,2}/\d{4})", text)
    return (name.group(1).strip() if name else None), (exp.group(1) if exp else None)


# The Status page places its tiles by position, so each value is found by where it sits next to its label.
STATUS_JS = r"""() => {
  const leaf = [...document.querySelectorAll('body *')].filter(e => !e.children.length && e.textContent.trim())
    .map(e => { const b = e.getBoundingClientRect();
      return {t: e.textContent.trim(), x: b.left, y: b.top, s: parseFloat(getComputedStyle(e).fontSize), w: b.width}; })
    .filter(e => e.w > 0);
  const find = t => leaf.find(e => e.t === t);
  const out = {};
  const v = find('Drainage Valve'), l = find('Current Water Level'), p = find('Set Point');
  if (v) { const c = leaf.filter(e => /^(open|closed?)$/i.test(e.t) && Math.abs(e.x - v.x) < 60 && e.y < v.y && v.y - e.y < 70);
    c.sort((a, b) => b.y - a.y); if (c[0]) out.valve = c[0].t; }
  if (l) { const c = leaf.filter(e => /^-?\d+\.\d+$/.test(e.t) && e.y > l.y && e.y < l.y + 140 && e.x > l.x && e.x < l.x + 400);
    c.sort((a, b) => b.s - a.s); if (c[0]) out.level = parseFloat(c[0].t); }
  if (p) { const c = leaf.filter(e => /^-?\d+(\.\d+)?$/.test(e.t) && Math.abs(e.y - p.y) < 12 && e.x > p.x && e.x < p.x + 400);
    c.sort((a, b) => a.x - b.x); if (c[0]) out.set = parseFloat(c[0].t); }
  const m = document.body.innerText.match(/Reading\s*:\s*\w+,\s*(\w+ \d+, \d{4} [\d:]+ [AP]M)/); if (m) out.ts = m[1];
  const g = [...document.querySelectorAll('a[href*="daddr="]')].map(a => a.href.match(/daddr=(-?[\d.]+),(-?[\d.]+)/)).find(Boolean);
  if (g) { out.lat = parseFloat(g[1]); out.lon = parseFloat(g[2]); }
  return out; }"""


def read_status(page):
    """Current level, set point, valve and position. Reads only; whatever is not found is left out."""
    try:
        page.get_by_text("Current Water Level", exact=True).first.wait_for(state="visible", timeout=8000)
        page.wait_for_timeout(1500)
    except Exception:
        pass
    d = page.evaluate(STATUS_JS)
    if d.get("ts"):
        t = None
        for f in ("%B %d, %Y %I:%M:%S %p", "%B %d, %Y %I:%M %p"):
            try:
                t = datetime.strptime(d["ts"], f)
                break
            except ValueError:
                pass
        d["ts"] = t.isoformat(sep=" ") if t else None
    return d


def open_meteo(req, url, sites, ids, **params):
    """One answer per site, in the order of ids. Free, no account."""
    res = req.get(url, timeout=60000, params={
        "latitude": ",".join(str(sites[i]["lat"]) for i in ids),
        "longitude": ",".join(str(sites[i]["lon"]) for i in ids),
        "precipitation_unit": "inch", "timezone": "America/New_York", **params})
    if not res.ok:
        raise Problem(f"Open-Meteo answered {res.status}")
    data = res.json()
    return data if isinstance(data, list) else [data]


def fetch_weather(playwright, db, sites, first):
    """Daily precipitation at each site, from `first` through the next 16 days."""
    ids = [i for i, d in sites.items() if d.get("lat") is not None]
    if not ids:
        return
    when = datetime.now(ZoneInfo("America/New_York"))
    today = when.date()
    back = min(PAST_DAYS, max(14, (today - first).days))
    req = playwright.request.new_context()
    try:
        data = open_meteo(req, FORECAST_URL, sites, ids, past_days=str(back), forecast_days="16",
                          daily="precipitation_sum,precipitation_probability_max")
        store_weather(db, ids, data, when)
        # Days older than that are fetched once and then kept.
        stop = today - timedelta(days=back + 1)
        if first <= stop:
            marks = ",".join("?" * len(ids))
            have = db.execute(f"SELECT COUNT(*) FROM rain WHERE day BETWEEN ? AND ? AND site IN ({marks})",
                              (str(first), str(stop), *ids)).fetchone()[0]
            if have < len(ids) * ((stop - first).days + 1):
                store_rain(db, ids, open_meteo(req, ARCHIVE_URL, sites, ids, start_date=str(first),
                                               end_date=str(stop), daily="precipitation_sum"), today)
    finally:
        req.dispose()


def store_rain(db, ids, data, today):
    """Past days and today. Today's total still includes hours that are only projected."""
    db.executemany("INSERT OR REPLACE INTO rain VALUES(?,?,?)",
                   [(i, d, p) for i, q in zip(ids, data)
                    for d, p in zip(q["daily"]["time"], q["daily"]["precipitation_sum"])
                    if p is not None and d <= str(today)])


def store_weather(db, ids, data, when):
    store_rain(db, ids, data, when.date())
    n = data[0]["daily"]["time"].index(str(when.date()))
    ahead = [{"daily": {k: v[n:] for k, v in q["daily"].items()}} for q in data]
    db.execute("INSERT OR REPLACE INTO info VALUES('forecast',?)", (json.dumps(pack_forecast(ids, ahead, when)),))


def pack_forecast(ids, data, when):
    return {"made": f"{when:%Y-%m-%dT%H:%M}", "days": data[0]["daily"]["time"],
            "sites": {str(i): {"p": d["daily"]["precipitation_sum"], "c": d["daily"]["precipitation_probability_max"]}
                      for i, d in zip(ids, data)}}


def export_csv(page, downloads, start, end, target):
    export = open_export_tab(page)
    set_date(page, "Start Date", start)
    set_date(page, "End Date", end)
    downloads.clear()
    export.click()
    deadline = time.time() + EXPORT_WAIT
    while not downloads:
        if time.time() > deadline:
            raise Problem("The website did not send a file.")
        page.wait_for_timeout(300)
    d = downloads[0]
    if d.failure():
        raise Problem(f"The download failed: {d.failure()}")
    target.parent.mkdir(parents=True, exist_ok=True)
    d.save_as(target)


def periods(start, end, size):
    while start <= end:
        stop = min(end, start + timedelta(days=size - 1))
        yield start, stop
        start = stop + timedelta(days=1)


def site_ids(db, cfg):
    """The sites in the settings, in that order, then any others seen before"""
    return list(dict.fromkeys([int(i) for i in cfg["counties"]] +
                              [i for i, in db.execute("SELECT id FROM sites ORDER BY pos")]))


def fetch(db, cfg, since=None, show=False):
    from playwright.sync_api import sync_playwright
    user, pw = load_login()
    today, problems, done = date.today(), [], []
    raw = HOME / "raw" / f"{datetime.now():%Y-%m-%d_%H%M}"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not show)
        ctx = browser.new_context(accept_downloads=True, viewport={"width": 1400, "height": 1000})
        ctx.set_default_timeout(45000)
        downloads = []
        ctx.on("page", lambda pg: pg.on("download", lambda d: downloads.append(d)))
        page = ctx.new_page()
        try:
            log("Signing in ...")
            sign_in(page, user, pw)
            names = set()
            for pos, aid in enumerate(site_ids(db, cfg)):
                # Each site is opened by its own address. The website's Next button does not lead to every site.
                known = db.execute("SELECT name FROM sites WHERE id=?", (aid,)).fetchone()
                try:
                    page.goto(f"{BASE}/Pages/Asset/Default.aspx?id={aid}")      # opens on the Status tab
                    try:
                        page.get_by_text(re.compile(r"Agri Drain\s*:")).first.wait_for(timeout=15000)
                    except Exception:
                        pass
                    name, exp = read_header(page)
                    if asset_id(page.url) != aid or not name:
                        raise Problem("its page did not open. Your login may no longer have access to it.")
                    if name in names:                   # never file one site's readings under another
                        raise Problem(f"the website showed {name} instead.")
                    names.add(name)
                except Exception as e:
                    msg = (str(e).splitlines() or [type(e).__name__])[0]
                    log(f"  {known[0] if known else aid}: FAILED - {msg}")
                    problems.append(f"{known[0] if known else f'Site {aid}'}: {msg}")
                    continue
                db.execute("INSERT INTO sites(id,name,expires,pos) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE "
                           "SET name=excluded.name, expires=excluded.expires, pos=excluded.pos",
                           (aid, name, exp, pos))
                now = read_status(page)
                old = db.execute("SELECT v FROM details WHERE site=?", (aid,)).fetchone()
                db.execute("INSERT OR REPLACE INTO details VALUES(?,?)",
                           (aid, json.dumps({**{k: v for k, v in json.loads(old[0] if old else "{}").items()
                                                if k in ("lat", "lon")}, **now})))
                last = db.execute("SELECT MAX(ts) FROM readings WHERE site=?", (aid,)).fetchone()[0]
                if since:
                    start = since
                elif last:
                    start = datetime.fromisoformat(last).date() - timedelta(days=cfg["overlap_days"])
                else:
                    start = today - timedelta(days=cfg["first_run_days"])
                try:
                    n = 0
                    for a, b in periods(min(start, today), today, cfg["days_per_export"]):
                        f = raw / f"{aid}_{re.sub(r'[^A-Za-z0-9]+', '-', name).strip('-')}_{a}_{b}.csv"
                        export_csv(page, downloads, a, b, f)
                        n += store(db, aid, f)
                    db.commit()
                    log(f"  {name}: {n} readings since {start}")
                    done.append(aid)
                    if n == 0:
                        problems.append(f"{name}: the export had no readings.")
                except Exception as e:                      # one bad site must not stop the others
                    db.commit()
                    msg = str(e).splitlines()[0] if str(e) else type(e).__name__
                    log(f"  {name}: FAILED - {msg}")
                    problems.append(f"{name}: {msg}")
                page.wait_for_timeout(1500)                 # go easy on the website
            try:
                lo, hi = db.execute("SELECT MIN(ts), MAX(ts) FROM readings").fetchone()
                first = max(datetime.fromisoformat(lo).date(), datetime.fromisoformat(hi).date()
                            - timedelta(days=cfg["dashboard_days"])) if lo else today
                fetch_weather(p, db, {i: json.loads(v) for i, v in db.execute("SELECT site,v FROM details")}, first)
                log("  Precipitation updated")
            except Exception as e:
                problems.append("The precipitation data could not be fully updated: " + (str(e).splitlines() or ["?"])[0])
        finally:
            browser.close()
    if not done:
        raise Problem("No site could be exported. " + " ".join(problems[:2]))
    return problems


# -------------------------------------------------------- ZENTRA Cloud sensors

def fetch_loggers(db, cfg, since=None):
    """New readings from each site's data logger. Returns the problems, one line each."""
    from playwright.sync_api import sync_playwright
    if not cfg["loggers"]:
        return []
    token = load_token()
    if not token:
        return ["The sensors were not updated: no ZENTRA Cloud token is saved. Run:  python smart_drainage.py zentra"]
    problems, today = [], date.today()
    with sync_playwright() as p:
        req = p.request.new_context(extra_http_headers={"Authorization": f"Token {token}"})
        try:
            for sn in dict.fromkeys(cfg["loggers"].values()):
                last = db.execute("SELECT MAX(ts) FROM sensors WHERE logger=?", (sn,)).fetchone()[0]
                start = since or (date.fromtimestamp(last) - timedelta(days=1) if last
                                  else today - timedelta(days=cfg["first_run_days"]))
                try:
                    n, page = 0, 1
                    while True:
                        got = store_logger(db, sn, zentra_page(req, sn, start, today + timedelta(days=1), page))
                        n += got
                        db.commit()
                        if got < ZENTRA_ROWS:
                            break
                        page += 1
                        time.sleep(ZENTRA_PAUSE)
                    log(f"  Sensors {sn}: {n} readings since {start}")
                except Exception as e:                      # one bad logger must not stop the others
                    msg = (str(e).splitlines() or [type(e).__name__])[0]
                    log(f"  Sensors {sn}: FAILED - {msg}")
                    problems.append(f"Sensors {sn}: {msg}")
        finally:
            req.dispose()
    return problems


def zentra_page(req, sn, start, end, page):
    for wait in (ZENTRA_PAUSE, ZENTRA_PAUSE, 0):
        res = req.get(ZENTRA_URL, timeout=120000, max_redirects=0, params={
            "device_sn": sn, "start_date": str(start), "end_date": str(end), "output_format": "csv",
            "per_page": str(ZENTRA_ROWS), "page_num": str(page)})
        if res.status == 429 and wait:
            time.sleep(wait)
            continue
        break
    if res.status in (401, 403):
        raise Problem("ZENTRA Cloud did not accept the token for this logger. Check the logger number, or " + (
            "the ZENTRA_TOKEN secret on GitHub." if CLOUD else "save a new token:  python smart_drainage.py zentra"))
    if not res.ok:
        raise Problem(f"ZENTRA Cloud answered {res.status}.")
    return res.body().decode("utf-8-sig")


# Depths of a TEROS 54 profile probe's four sections, top to bottom, when it is installed level with the surface.
PROFILE = {"TEROS 54": ["15 cm (6 in)", "30 cm (12 in)", "45 cm (18 in)", "60 cm (24 in)"]}


def store_logger(db, sn, text):
    """Readings by time, as {"measurement|port": value}. Values the logger marked as errors are left out.
    A probe that measures the same thing at several depths gets "measurement|port.1", ".2" and so on, top to bottom.
    ZENTRA Cloud's CSV is used because its JSON does not say which depth a value is from."""
    head, mark, body = text.partition("timestamp_utc,")
    if not mark:
        if re.search(r"Num readings,\s*0\b", head):
            return 0
        raise Problem("ZENTRA Cloud's answer was not in the expected form.")
    rows, about = defaultdict(dict), json.loads((db.execute("SELECT v FROM info WHERE k=?", (f"logger {sn}",))
                                                 .fetchone() or ["{}"])[0])
    cols = about.setdefault("cols", {})
    name = re.search(r"^Device name,(.*)$", head, re.M)
    about["name"] = name[1].strip() if name and name[1].strip() else sn
    lines, parts = list(csv.DictReader(io.StringIO(mark + body))), defaultdict(set)
    for q in lines:
        parts[q["measurement"], q["port_num"]].add(int(q["sub_sensor_index"] or 0))
    order = {k: {x: i + 1 for i, x in enumerate(sorted(v))} for k, v in parts.items()}
    for q in lines:
        what, port = q["measurement"], q["port_num"]
        nth = order[what, port]
        key = f"{what}|{port}" + (f".{nth[int(q['sub_sensor_index'] or 0)]}" if len(nth) > 1 else "")
        if key not in cols or cols[key]["sensor"] != q["sensor_name"]:
            cols[key] = {"sensor": q["sensor_name"], "unit": q["units"].strip()}
        got = rows[int(q["timestamp_utc"])]
        if q["value"] and q["error_flag"].lower() != "true":
            got[key] = float(q["value"])
    db.executemany("INSERT OR REPLACE INTO sensors VALUES(?,?,?)", [(sn, t, json.dumps(v)) for t, v in rows.items()])
    db.execute("INSERT OR REPLACE INTO info VALUES(?,?)", (f"logger {sn}", json.dumps(about)))
    return len(rows)


def depth_of(sensor, port):
    """Which section of a profile probe, in words, or None"""
    port, _, nth = port.partition(".")
    return (PROFILE.get(sensor) or [f"Section {i}" for i in range(1, 100)])[int(nth) - 1] if nth else None


# Kept and listed with their latest value, but not drawn as graphs.
NOT_DRAWN = {"Battery Percent", "Battery Voltage", "Logger Temperature", "Reference Pressure", "RH Sensor Temp",
             "X-axis Level", "Y-axis Level", "Lightning Activity", "Lightning Distance", "Max Precip Rate", "Wind Direction"}


def logger_data(db, cfg, sid):
    """Hourly sensor values for a site's page, or None"""
    sn = cfg["loggers"].get(str(sid))
    about = db.execute("SELECT v FROM info WHERE k=?", (f"logger {sn}",)).fetchone() if sn else None
    last = db.execute("SELECT MAX(ts) FROM sensors WHERE logger=?", (sn,)).fetchone()[0] if about else None
    if not last:
        return None
    about, zone = json.loads(about[0]), ZoneInfo(cfg["display_time_zone"])
    local = lambda ts: datetime.fromtimestamp(ts, zone).replace(tzinfo=None)
    hour = lambda t: int(t.replace(minute=0, second=0, tzinfo=timezone.utc).timestamp() // 3600)
    rows = [(local(ts), json.loads(v)) for ts, v in db.execute(
        "SELECT ts,vals FROM sensors WHERE logger=? AND ts>? ORDER BY ts", (sn, last - cfg["dashboard_days"] * 86400))]
    hours = sorted({hour(t) for t, _ in rows})
    index, out = {h: i for i, h in enumerate(hours)}, []
    for key, c in sorted(about["cols"].items()):
        name, port = key.rsplit("|", 1)
        now = next((v[key] for _, v in reversed(rows) if key in v), None)
        if now is None:
            continue
        m = {"n": name, "p": port.partition(".")[0], "s": c["sensor"], "u": c["unit"], "now": now}
        if depth_of(c["sensor"], port):
            m["d"] = depth_of(c["sensor"], port)
        if name not in NOT_DRAWN and c["sensor"] != "Unrecognized":
            b = defaultdict(list)
            for t, v in rows:
                if key in v:
                    b[index[hour(t)]].append(v[key])
            join = sum if name == "Precipitation" else max if name == "Gust Speed" else mean
            m["v"] = [round(join(b[i]), 3) if i in b else None for i in range(len(hours))]
        out.append(m)
    return {"sn": sn, "name": about["name"], "ts": rows[-1][0].isoformat(sep=" "), "t": hours, "m": out,
            "notes": logger_notes(out, hours, dict(db.execute("SELECT day,p FROM rain WHERE site=?", (sid,))), rows[-1][0])}


def logger_notes(measures, hours, estimate, newest):
    """Things about the station itself that make its readings doubtful"""
    notes = [f"Port {m['p']} on the logger has something that ZENTRA Cloud does not recognize, so it gives no usable "
             "readings. Check that sensor or its port setting." for m in measures if m["s"] == "Unrecognized"]
    gauge = next((m for m in measures if m["n"] == "Precipitation" and m["u"] == "mm"), None)
    if gauge:
        days = defaultdict(float)
        for h, v in zip(hours, gauge["v"]):
            days[str((datetime(1970, 1, 1) + timedelta(hours=h)).date())] += (v or 0) / 25.4
        both = sorted(d for d in days if d in estimate and d < str(newest.date()))[-30:]
        got, est = sum(days[d] for d in both), sum(estimate[d] for d in both)
        if est >= 0.5 and got < est * 0.25:
            a, b = (datetime.fromisoformat(d) for d in (both[0], both[-1]))
            notes.append(f"The station's rain gauge recorded {got:.2f} in from {a:%b} {a.day} to {b:%b} {b.day}, while "
                         f"Open-Meteo estimates {est:.2f} in there. Do not rely on this gauge until it has been checked.")
    tilt = max((abs(m["now"]) for m in measures if m["n"] in ("X-axis Level", "Y-axis Level")), default=0)
    if tilt > 5:
        notes.append(f"The station reports that it is tilted by about {tilt:.0f}°. Its maker, METER, "
                     "says it must be within about 2° of level to measure rain.")
    return notes


# ---------------------------------------------------------------- reading CSV
# The export's columns are detected, not assumed.

DATE_FORMATS = [d + t for d in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%m-%d-%Y", "%d-%b-%Y", "%b %d, %Y", "%Y/%m/%d")
                for t in ("", " %I:%M:%S %p", " %I:%M %p", " %H:%M:%S", " %H:%M", " %H:%M:%S.%f")]
_last_format = [DATE_FORMATS[0]]


def parse_date(s):
    s = re.sub(r"\s+", " ", (s or "").strip()).replace("T", " ") if re.match(r"\s*\d{4}-\d\d-\d\dT", s or "") \
        else re.sub(r"\s+", " ", (s or "").strip())
    s = re.sub(r"\s*(?:[ECMP][SD]T|UTC|Z|[+-]\d\d:\d\d)$", "", s)
    if len(s) < 6 or not any(c.isdigit() for c in s):
        return None
    for f in (_last_format[0], *DATE_FORMATS):
        try:
            v = datetime.strptime(s, f)
            _last_format[0] = f
            return v
        except ValueError:
            pass
    return None


def parse_num(s):
    m = re.fullmatch(r"\s*([-+]?[\d,]*\.?\d+(?:[eE][-+]?\d+)?)\s*(?:[\"'%]|[A-Za-z°/]{1,8})?\s*", s or "")
    try:
        return float(m.group(1).replace(",", "")) if m else None
    except ValueError:
        return None


def parse_time(s):
    for f in ("%I:%M:%S %p", "%I:%M %p", "%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime((s or "").strip(), f).time()
        except ValueError:
            pass
    return None


def read_export(path):
    """-> list of (datetime, {column: text})"""
    data = Path(path).read_bytes()
    enc = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    try:
        text = data.decode(enc)
    except UnicodeDecodeError:
        text = data.decode("cp1252", "replace")
    if text.lstrip()[:1] == "<":
        raise Problem("The website sent a web page instead of a CSV file.")
    delim = max(",\t;", key=text[:5000].count)
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delim) if any(c.strip() for c in r)]
    # header = the row just above the first row that has a date and at least one more value
    for i, r in enumerate(rows):
        when = [j for j, c in enumerate(r) if parse_date(c)]
        if i and when and sum(bool(c.strip()) for c in r) > 1 and len([c for c in rows[i - 1] if c.strip()]) > 1:
            head, body = rows[i - 1], rows[i:]
            break
    else:
        return []
    names, used = [], {}
    for j, h in enumerate(head):
        h = re.sub(r"\s+", " ", h).strip() or f"Column {j + 1}"
        used[h] = used.get(h, 0) + 1
        names.append(h if used[h] == 1 else f"{h} ({used[h]})")
    d = next((j for j in when if j < len(names) and re.search("date|time|stamp|reading", names[j], re.I)), when[0])
    t = None
    if all((v := parse_date(r[d])) is None or v.time() == datetime.min.time() for r in body[:50] if len(r) > d):
        t = next((j for j, c in enumerate(body[0]) if j != d and parse_time(c)), None)
    out = []
    for r in body:
        ts = parse_date(r[d]) if len(r) > d else None
        if not ts:
            continue
        if t is not None and len(r) > t and (tm := parse_time(r[t])):
            ts = datetime.combine(ts.date(), tm)
        out.append((ts, {names[j]: c.strip() for j, c in enumerate(r)
                         if j < len(names) and j not in (d, t) and c.strip()}))
    return out


def open_db(path=DB):
    db = sqlite3.connect(path)
    db.executescript("""
      CREATE TABLE IF NOT EXISTS sites(id INTEGER PRIMARY KEY, name TEXT, expires TEXT, pos INTEGER);
      CREATE TABLE IF NOT EXISTS readings(site INTEGER, ts TEXT, vals TEXT, PRIMARY KEY(site, ts)) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS details(site INTEGER PRIMARY KEY, v TEXT);
      CREATE TABLE IF NOT EXISTS sensors(logger TEXT, ts INTEGER, vals TEXT, PRIMARY KEY(logger, ts)) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS rain(site INTEGER, day TEXT, p REAL, PRIMARY KEY(site, day)) WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS info(k TEXT PRIMARY KEY, v TEXT);""")
    return db


# The export has about 60 columns, nearly all of them settings. The history on GitHub keeps only the measurements.
KEEP = re.compile(r"^(level \d+.*|water level.*|set point.*|(lower|upper) valve status|drainage valve|total flow.*|battery.*|"
                  r"local temperature|bottom structure elevation)$", re.I)


def measurements(vals):
    return {k: v for k, v in vals.items() if KEEP.match(k)} if CLOUD else vals


def store(db, site, path):
    rows = [(ts, measurements(v)) for ts, v in read_export(path)]
    db.executemany("INSERT OR REPLACE INTO readings VALUES(?,?,?)",
                   [(site, ts.isoformat(sep=" "), json.dumps(v)) for ts, v in rows])
    return len(rows)


def column(key, c):
    name, port = key.rsplit("|", 1)
    depth = depth_of(c["sensor"], port)
    return f"{name}, port {port.partition('.')[0]}{', ' + depth if depth else ''}" + (f" [{c['unit']}]" if c["unit"] else "")


def write_sensor_csvs(db, cfg):
    """One tidy file per data logger, times in the display time zone."""
    zone = ZoneInfo(cfg["display_time_zone"])
    (HOME / "data").mkdir(exist_ok=True)
    for sn in dict.fromkeys(cfg["loggers"].values()):
        about = db.execute("SELECT v FROM info WHERE k=?", (f"logger {sn}",)).fetchone()
        if not about:
            continue
        cols = dict(sorted(json.loads(about[0])["cols"].items()))
        try:
            with open(HOME / "data" / f"sensors-{sn}.csv", "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["Timestamp", *(column(k, c) for k, c in cols.items())])
                for ts, v in db.execute("SELECT ts,vals FROM sensors WHERE logger=? ORDER BY ts", (sn,)):
                    v = json.loads(v)
                    w.writerow([datetime.fromtimestamp(ts, zone).strftime("%Y-%m-%d %H:%M"), *(v.get(k, "") for k in cols)])
        except PermissionError:
            log(f"  Sensors {sn}: the CSV is open in another program, so it was not updated this time.")


def write_site_csvs(db):
    """One tidy file per site with the whole history, for Excel."""
    folder = HOME / "data"
    folder.mkdir(exist_ok=True)
    for sid, name in db.execute("SELECT id,name FROM sites").fetchall():
        rows = [(ts, json.loads(v)) for ts, v in
                db.execute("SELECT ts,vals FROM readings WHERE site=? ORDER BY ts", (sid,))]
        if not rows:
            continue
        cols = list(dict.fromkeys(k for _, v in rows for k in v))
        try:
            with open(folder / (re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-") + ".csv"), "w",
                      newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["Timestamp", *cols])
                w.writerows([ts, *(v.get(c, "") for c in cols)] for ts, v in rows)
        except PermissionError:
            log(f"  {name}: its CSV is open in another program, so it was not updated this time.")


# ----------------------------------------------------------------- processing

def kind(col):
    c = col.lower()
    if re.search(r"valve|mode|command|pump|delay|discrete|timer", c):
        return "state"
    if re.search(r"set ?point", c):
        return "set"
    if re.search(r"elevation|distance|latitude|longitude|\bid\b|serial", c):
        return "fixed"
    if re.search(r"water level|level ?\d*\b", c) and not re.search(r"timer|height|duration|number", c):
        return "level"
    if "flow" in c:
        return "flow"
    if re.search(r"batt|volt", c):
        return "battery"
    return "other"


def short(name):
    s = re.sub(r"\(?\s*,?\s*RSG\d+\s*,?\s*SN\d+\s*\)?", "", name)
    return re.sub(r"^OH,\s*(GLRI,\s*)?", "", s).strip(" ,") or name


def is_open(text):
    """1 open, 0 closed, None unknown. On the website's own charts 0 is Close and 1 is Open."""
    t = str(text or "").strip().lower()
    return 1 if t in ("open", "opened", "1", "1.0", "true", "on") else \
        0 if t in ("close", "closed", "0", "0.0", "false", "off") else None


def mean(v):
    return sum(v) / len(v) if v else None


def summarize_site(rows, cfg):
    """rows: [(datetime, {column: text})] in time order -> hourly averages for the graphs"""
    cols = list(dict.fromkeys(k for _, v in rows for k in v))
    kinds = {c: kind(c) for c in cols}
    cut = rows[-1][0] - timedelta(days=cfg["dashboard_days"])
    hour = lambda t: t.replace(minute=0, second=0, microsecond=0)
    hours = sorted({hour(t) for t, _ in rows if t > cut})
    index = {h: i for i, h in enumerate(hours)}

    def hourly(col, convert):
        b = defaultdict(list)
        for t, v in rows:
            if t > cut and col in v and (n := convert(v[col])) is not None:
                b[index[hour(t)]].append(n)
        return b

    series = {}
    for c in cols:
        if kinds[c] not in ("level", "set", "flow", "other"):
            continue
        # The website gives the set point as a depth ("12.0 down"); levels are negative below the field.
        b = hourly(c, (lambda s: -abs(n) if (n := parse_num(s)) is not None else None) if kinds[c] == "set" else parse_num)
        if not b:
            continue
        seen = {n for v in b.values() for n in v}
        # Sensors that are not connected report one unchanging number, such as Level 2 at the bottom of the structure.
        if kinds[c] in ("other", "flow") and len(seen) < 2 or \
                kinds[c] == "level" and re.search(r"[2-9]\D*$", c) and max(seen) - min(seen) < 0.5:
            continue
        series[c] = {"kind": kinds[c], "v": [round(mean(b[i]), 3) if i in b else None for i in range(len(hours))]}
    # The gate at the bottom is the lower valve; "Drainage Valve" is the same thing in another export format.
    valves = [c for c in cols if re.search(r"^lower valve status|^drainage valve", c, re.I)] or \
             [c for c in cols if re.search(r"valve status", c, re.I) and not re.search(r"upper|irrigation", c, re.I)][:1]
    b, valve_now = defaultdict(list), None
    for t, v in rows:
        n = next((x for c in valves if (x := is_open(v.get(c))) is not None), None)
        if n is not None:
            valve_now = n
            if t > cut:
                b[index[hour(t)]].append(n)
    valve = [round(mean(b[i])) if i in b else None for i in range(len(hours))] if b else None
    last = lambda c: next((v[c] for _, v in reversed(rows) if c in v), None)
    levels = [c for c in series if kinds[c] == "level"][:3]
    setp = next((c for c in series if kinds[c] == "set"), None)
    return {"t": [int(h.replace(tzinfo=timezone.utc).timestamp() // 3600) for h in hours], "series": series,
            "levels": levels, "set": setp, "valve": valve,
            "now": {"level": parse_num(last(levels[0])) if levels else None,
                    "set": -abs(parse_num(last(setp))) if setp else None,
                    "valve": valve_now,
                    "ts": rows[-1][0].isoformat(sep=" ")}}


def structure_depth(cfg, sid):
    """Inches from the field surface to the bottom of the structure, or None when it has not been entered"""
    v = cfg["structure_depths"].get(str(sid)) or DEFAULTS["structure_depths"].get(str(sid))
    try:
        return abs(float(v)) if v else None
    except (TypeError, ValueError):
        raise Problem(f"structure_depths in {CONFIG}: '{v}' for site {sid} is not a number of inches.")


def past_rain(db, sites, forecast):
    """{day list, inches per day for each site} for the days the water level graphs cover"""
    first = min((s["t"][0] for s in sites if s.get("t")), default=None)
    if first is None or not forecast:
        return None
    first = str((datetime(1970, 1, 1) + timedelta(hours=first)).date())
    rows = {(i, d): p for i, d, p in db.execute("SELECT site,day,p FROM rain WHERE day>=?", (first,))}
    days = sorted({d for _, d in rows})
    return {"made": forecast["made"], "days": days,
            "sites": {str(s["id"]): [rows.get((s["id"], d)) for d in days] for s in sites}} if days else None


def payload(db, cfg, now=None, note=""):
    """Everything the page shows"""
    now = now or datetime.now()
    info = dict(db.execute("SELECT k,v FROM info"))
    web, show = ZoneInfo(cfg["website_time_zone"]), ZoneInfo(cfg["display_time_zone"])
    local = lambda t: t.replace(tzinfo=web).astimezone(show).replace(tzinfo=None)
    sites, flags = [], []
    for p in json.loads(info.get("problems", "[]")):
        flags.append(["critical" if p.startswith("The last run failed") else "warning", p])
    details = {i: json.loads(v) for i, v in db.execute("SELECT site,v FROM details")}
    for sid, name in db.execute("SELECT id,name FROM sites ORDER BY pos").fetchall():
        rows = [(datetime.fromisoformat(ts), json.loads(v)) for ts, v in
                db.execute("SELECT ts,vals FROM readings WHERE site=? ORDER BY ts", (sid,))]
        # Exports are taken to be in the website's time zone. If that would put the newest
        # reading in the future, they are already in local time and are left alone.
        if rows and local(rows[-1][0]) <= now + timedelta(minutes=15):
            rows = [(local(t), v) for t, v in rows]
        d, nm = details.get(sid, {}), short(name)
        s = {"id": sid, "name": nm, "full": name, "county": cfg["counties"].get(str(sid)),
             "lat": d.get("lat"), "lon": d.get("lon"), "depth": structure_depth(cfg, sid),
             "farmer": cfg["farmers"].get(str(sid)), "logger": logger_data(db, cfg, sid), "now": {}}
        if rows:
            s.update(summarize_site(rows, cfg))
        # The Status page is the newest source, so it wins where it has a value.
        ts = local(datetime.fromisoformat(d["ts"])).isoformat(sep=" ") if d.get("ts") else None
        if ts and (not rows or datetime.fromisoformat(ts) >= rows[-1][0] - timedelta(hours=2)):
            fresh = {"ts": ts, "level": d.get("level"), "valve": is_open(d.get("valve")),
                     "set": -abs(d["set"]) if d.get("set") is not None else None}
            s["now"].update({k: v for k, v in fresh.items() if v is not None})
        if s["depth"] and s.get("levels"):
            low = min((v for v in s["series"][s["levels"][0]]["v"] if v is not None), default=0)
            if low < -s["depth"] - 1:
                flags.append(["warning", f"{nm}: the water has read {-low:.1f} in below the surface, deeper than the "
                              f"{s['depth']:g} in entered for the bottom of the structure. Check that depth."])
        sites.append(s)
    forecast = json.loads(info.get("forecast", "null"))
    return {"made": f"{now:%A, %B %d, %Y at %I:%M %p}".replace(" 0", " "), "note": note,
            "at": int(time.time()), "me": {"name": cfg["your_name"], "email": cfg["your_email"]},
            "sites": sites, "flags": flags, "forecast": forecast, "rain": past_rain(db, sites, forecast)}


def build(db, cfg, out=DASHBOARD, now=None, note=""):
    html = page_html(json.dumps(payload(db, cfg, now, note), separators=(",", ":")).replace("</", "<\\/"))
    tmp = Path(str(out) + ".tmp")
    tmp.write_text(html, encoding="utf-8")
    os.replace(tmp, out)
    return out


# Typefaces inside the page, so it looks the same offline: Funnel Display and Funnel Sans,
# Copyright 2024 The Funnel Project Authors, SIL Open Font License 1.1 (openfontlicense.org).
FONTS = {
    "Funnel Display": "d09GMgABAAAAAELUABUAAAAAk5gAAEJeAAEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAGoFuG7sMHIVqP0hWQVKCNz9NVkFSOwZgP1NUQVR0JyYAhGIvVBEICvAk2icLg2YAMNVwATYCJAOHOgQgBYRIByAMBxtHhRXTbZ5yOxBQRPXEA+6YxwFWY2pEJStw9v+3BDqGWPBPAXVbjh2Lri4Nu5rSRqXynOmzva+YajzCaofR3ecOoF2qjayOJj00HVuIYBZMgFKVzlajUulmsEmuOmvVYgUSnoUnn+wV/zZ8oSJ6WG4SIpHIj94i8MrRiM/BLAwmYstACksjJJltf553259773sPfBIi4lj0IkMkNDIiMtykZKhE/iIxP250ZzhbNrYt2zaXze33jzVwNsb4wv/zh+i542WMLRTroAh0TaKCF4zyCZ7fH/Rzzn0rMMLIdlunTQxxQ9oMNVXhQ7zz/27W3wSCleK7044wYoyuWVesM+t9Ln/yZxroE/sSk55uxzriNaECBAgWJHESEgIJCZma268hqYinhkduoRIjpIkbPh96N+unkpAEiRAshEAEElKaIt6UBimlxrKcmU5z90Ts9/2Z+Kqw2nbNIKJuO49PX3NaAnFACXJ1R2t+fVUDTc9wwi95iIcgLKFQZ0T3ZNkdCk8AH3EBILAZwk3/b/thRu1388qsnVCxtVBqwQMESIIECZAgWqQO1NfSSX0qXd/WZ53pU3UdHpifLxCfx+c4juN4PF4DAhAI9Htz/jsjGc6fa718KhILEutRgMvkrbNYtbt2RUSBK1PLdJo8s3y7+JcZ+ZVfeXxdkLxxoYzNVB/JVT6YwXIdQC4B8H4JkscFjbQgz8zhHM4TxD0L5Fneyb21kXUD8//7HuS94clZHylS5kyS/WcyQaIsdD5SHinIZNW0pBp1qfQhjZ3Zh4wSIDqjg8fg3uX1nEofkj6pysj7ISbkMjKAfmYAU0YZUFPmslVTpbWhEBCCW2fQkxt53Z+FYZ329aqFMB5mQgMhY1mZ4LP7x0sp16WKFKn3HGNpZcDnvt7autZ2PWqoUkJxgsRMCLGe+/3vJUCIJABiAE0AWrGIEBISCNFohpkQCokpMAAGngXe2AqD3v2YG0QAESqFlGuANJoJ+973EBcXoks3os8NxB2PIQgGIIBBhObqZtkQApDSAQEgslAb/38XaIzCdX6dJmmuMzAtJPy7FsyN4h9ecLP+YCgsRGOyqiXT2Xyp3qjX6YwTl72OwFKwwAteTBkg3P/dWQFCFADo75dzYc6+39UVIBtHDwIOlC5JkEipyr4YtrGh6nTrdZtKakUQYBAC66JWzJIB1PK7SpaOZi1iqFoOaAMmvwo3SLSPedjGGVHZB9NUFEMk5TG6TNYz/a5fCdsyEgD5WQDKRGj7hmHyhQjMaanYkG5INij6zdyZ8iRnbq4t74y22Tots2Rmj3PyJ2MMoxnlcOMzAupdn/RWi13rjZ7psR7s7m5qy+2d19yZra6j2U1rTHVVVFpJWQrIj+lMOnO5lrZsTUuWZHacKYk95sRFza5xCYgkQsLH//uVH7jmnJd8yxfd5t28c3/llV7gRle50Fm22OgYa6w0Zx+LzKB3uidCm1rQDZ3RYe3UBjVrnqqVKwvVjIqRThEKkXRzUxKxCICEKh4Afl3h4dqpAh5zA0B9ANk2EULNr1n8gyjTClRDg22FMSFp84NZ2mXBqAS0kzrBAoIrgjsiQtwoyAqjTpVfblhelNDLZmrevSoxT28E9fVFtl5WLHOmCHy/gKXo1y2whgxEpJI3DXc9uYqZ7gwbl+Tn5ZdB03nR1ukScmdHxNZ8mA5tZh7cqxJmvRYkNeTZWn3jrGiVrShTRk/qKcvsac3FCO52oU/7xe5lrhWbVKBXdhdl0KYo5Zem2axiQ683HUpkKQNVQqGvAGmhOQwggRTRS4tBxC43FKb9IsZy9F9ougvflv3XIS5KyKRSRgik85oyVMQCzrC1YO9bBcnxMfrLptO+yYhg3IYi8WcWbiCwMmKjJcl93Qb0uWzWg9iIbE+HosjVoIA0qCSRGwuv2wVRgjexr+FKQY0UgYUF9DkLqnMcfILNgOCJOQ3HwcfzmqjbxxseuIy7x2lADYrqpAbTJSSJSEwTMYS+oRKlVvnE2QnoLr3cGZESp0giC22rC1BsbbjWtAagkxI6Re8IpSxO/FsXIvdfcotIykTbs9QmaWJ69w3XgkR3XC/ynyRK/VBmS59XLAdVvq62hQIiEldFeLin4ecmY3Bg8rc9s89qnge3zZ0prM4Bm0DBV+4U1t7KTi3DOR6KAvWZ8sGCDTigsXhnKUdtnR0SIQWXd9cNNxTpeRs0AAIpmbHfVOeOR+rRwL3tKgByAD5iREJFZ+KPIe/CTLIqUh0xlxuMD8+a1e8LQgHQkMMI6N8PACDvjiFXtQNN4eMyvIbAAEg43b/nHgHiw/9u+csVrc6VU4AOH+JurqWWa7bCSqustkaLXRhbSW1T2qnWrHeeLmi6F9Rg50ylORAMdua6sGUrdj/kZmkJpA18TFpRgJXmqmyucWhR882t7Y50gJGasLb1STMkPIKxbKXbGdZxVqOWWW6kNQOapFuwMvFShtMe3Tgi/h8KH8kkvA0E8GKAAdifdADkghQkbKh8Y9tGs23ZbMKq7ait15j3nOLlWHWn+l0qSriBXHOBzOcrK9d6bQPD81bOhA8WfevpOtQ6ypXrPmJy/7qfKo0nBb58D/cHOHdJqyv6eXSLr/0YbXHV0kQd137ZJtK2ctoVanIV8d262GOjbIZe4bblMox3ywQVpl0o0F5CxrAQdYicip6tosS4HojPZifXQH3iDqkibXO6ZxnL7iQxw2PLuuVxwi6PTzB2YcLEnPtQgK6xD93RfhJs49QqXZB2RsdpqOwe87AR6hQPyvICUCZDgbvbvt6pS2ZOBna4kX3oJ82ojfhT2wYEhValCnX7AgBbCH1rcG7HMizA7pPDLnuaTzOdDc2hi/uD+zJsqOcdXwDQbRtuRO7U30LbbdXcmugwpFNnuZTgS5nUtO/Rw7BEm8/FZnVUbKAF4hYov77tfaBuk6Uhwl+rItbxEPnP91JBIUz7P0wc3hfmKR53TampqdFzqDZhfjuYDgJYBsO8A3rqxjrUUYSf291DOVH506C5e/9mJSbnufxXZMbloh9HeVje2ce9IU3V+ap5Olyfr41uD+6QwIeHB2t6daYupCO2aXRi6TzT3Y43nMxykpuc5rnOvn6e866Y7yMdljK7SYIqEv59bCSEj+HGDcJyRwh4QSQkCG+BkGCDIDJhCKWhEBUVIlwZieABhn3Km5qGm5G03I2SzgF0RhOK6uxpjAQ8iZ0pBiZYKouldfaSzowywdAsJmW2snImG2fJXvyhQlgRTHMwpZixEqaVskgZU8o/5adCNdZ0Tnw1YgLVqkc3IJIPw4nYh8s9bLeDvyfhEfo6FdjHGfZxTvuw/QIPF10h8Oe0ABbrPdDgSEgDQiFxVXsFhIQ+ghcOJNUeGAUkDOZTPh5iKBVpf8IXIm8QBAiEJ/mZeKwEZUaiIQzGopNgLLkzYWTCSOVB0lgind2ZGZsglLdDbDIsY2VKJg9kE+x5cjcFiEJCRhEgkMAf3iAYDAo8DASPAhTFQR/gS/tfvDi8REpjBCNYggFeGJDy73YxAwBKFBlDKZRF6puNuTBd/R3wIV2FSO48zQfgS/p/Z1+lSbTVPIQAqLMAQOhZAESOAiBkl8kk8zovStLEakP6Viozi4kyfGAS2weFP9UKKQdA7CK1x+mAKunIYp7pVcWJqakEtUnXQfXUkPkw7O3VnjnVL3Xgzf0wlgPL/PiMyHHzLfcty+Mza1aZDH0RG2RqUlNS0x+wdTau0xi81oMpkNyHep1JtV/M3/azvAqyfpPAL8Ck/cVFOWDeX5lXBikVDF1iDlfUlIPuuETqiTuABQ8UCATkJrj8wwHRpnWqkF0h8hEfvnLBTPlMglDWgkBkdS0hIUzTJbSZEdmssSEVgnxQNUxVweHaUi1AVo7lOZa4lFZNYz5YnF/agDhkPkyIsU6YmGs902iOmswzN4YFldEUjCFix0KI1TjQZKK0RQE+vxXjm9d8NgRPiHwwRjNchI7KPrTETEihSkCEDbaLtJHrS9AwPscvE4BjqWyVNus8WkWTJzMQ87I5Odsip7oEYCKZblxpHlB8sgy42eIRFvXpCzYyfnYAgFcLlvmUzhb+QmZ4zO4s7158nuDxPPh8hqENXDPo0aYfJWqIuuO4h4PZkGQx9LMCHr9A7hFI0J6YBbYly3fWu8PzxNOeF+N5JOLxaIO9a2SSHgN0OhBidTeadSlCd6eFbmwHYxLrSfC5J7GY94TNpvQ18AuKmMdEbGTkJ288EL7g9d30x7cv+stO9we5QhmpjdInmfM/UiMGR1y1Y87q6QAANQfzaya3BdV4Psq3EwEpKvdLBQ1Ie/wDAJn83NEN9OGgMJqAovYUEGhYmpgO7bihYurEawkgWpI3rFXhLVECAwhEqfcmgAQDIAg+9dfhRAAAAn4UNOKYIACAAqkAIABwYLQawLcA6CnoWXPfBltLW3TfuyXhaDXIu0c7cARPl5WvW4N3yQtDg0YY2/9uAGynW4Kg++ijMg2ASByK2DCjzdbmjH601UR/5pzxQIQifO6MC+CknIyTc1GcgWsbJMnE/RaAoxZlp2POxXBZ1EOAlIefcn5c0AFHt6Yv6xD3y/j/qD/yh7+KSZiZ8hYAAJ0Xy4nOobKmM891oPggIJEA0vzmgTcAXaI4QnRa83h1W+3ykYO+959PdDjplAN+ts1RWx1a4vwn+6ff/WGPjyFuWAJCXiS8+QgUTGogjoySSrgIw6iNpDWKTpSzDjvnXyfcNUYigyRGqdKkM5ssk02WqT5UpFiJUuUqTOdUo1aD0752xt+22O1bP/rOT77xmTs+N8tV//jCI1/5yyab3fOpfR7baLZr1ltng71oGMFDYfC5E/Mg4imALz/+BhhEbrAQCkP8KpTGcJFGGG2oMrH0osWLESfBWCbjpBhv0kz+7k6WLY9djgK5fpOvWqUq09RxqBem0GVXnHfRJRcgACIYIsHgUx6paMkomgEEKWubGeAyFPgVNZTeKdSC/knUUp0lg9VyqGh64nuNPgXgBRD+BUieAZBHAL4MAAAArhvmGRvVgDUWjTNBSlRtn/aZ4HoXsas2sncT+DuBRYKrkFbjyfjVtPkBrbbGZSZpe9WcWvbRLuwg4BbwLOxgAhSLr/4lfbGwwIASABQ+mXm1uT+WsICCidY5eMJyrTuBjkNrli3ToUjsaNRLZyIddz3UdZvpeZWrJDKmHWwFsha2amEzZnWZToWVXpnN1FCtbcHWnUo4cun8SlpTZX9sOp0LIddcC1i33cp0rG3fT1CtVGGqyVSGLQfsp2PZRk1TLNDxkkabWchaxkXR9LRScWpCsFvDaW3YjWFRtIsi0ypJeF530q6vztRtL8sdKS9SXRhmsdjuHKE7MhWWJFmo2/AUnhBf2GhKkfkNV7RM2dyulptZtSDl1fRh7c6lUyzfcFVLwX/jdl0vO5oVjjlOMi91SSo03IC56U8nz+3h4Qu0sBeRVVSGisZa3qBCGWiHNEXN05Sm6RUzjkk9acLyTokcymhkoguVK2RgpEieL2TrKhii15eBTTsSQ7FjjGmfIJWRTCTZJbVvGcnxyHHdmoYw5jPm1oC7Nfz3yPxzuMX++2qgvvjpo3a75ytfOqoM9JwBtFcJWhum7QdeUjlC/USTl0ihNMzLQZK9iM9Hu34xL9GdxRKog1A3lLieRob6olQfrn6PRcUT3pugScrJ05JnZ2wZI2nBjZGnI0h7szuybz/pNfPx1LmBrbLi47Ip6xgO0EL08IJSekYLvQo83Y07atDMnskFV1PyJMjXooGE5Y3RIEQG44kj3pUyH8VmRYqq/XDxYuzjPU5m8XNHYWc5vzelmPc6OTTjabSf7D1TQKb+2BTeP4gTclPT4+S945YmhYetkyDB1/BOjHULE+eMYYWlZywqCyzVJnVg88zutmfhsJ2zMMQGQy2PVBhcvQEScjs5QCyhNrVxYEhMNJ1MPV+WyVzkDtJpjkqsHfeO5aH56IcEbYdKS3Z2CsboCUeegaeRgd1Gn6w/XmjyqJwY+/+qOekLw9cisM/w5Cf2nsfssJpM6uwEL2b1Sd3GpYiipulhnoAjPx1uB1TnNvfoMR2WTkwGme56EuQ0OyDmS+MiqLKu9SETezlNmdekre2TNHrHOjov6bPQV92WfsTUi9riZ6C5TKIiX32soU40eqdRLmk2T6PUOmrWYCmleXMlXECzJd46Rphs/ybtG4yAhwUb6hmi1RhzhC2StEji6WhYY5+yv+xJG5v/SnHm7A22qqIN3vWzv6Lf2T7k25YVnH1yGakVDmHTCR6eDPoJzzww0NvHQBwqMlq0l57GaKyGDBc8DcMFNDBa9PT+a54sNkOFxf8D0Qalh3WpPRoKBxk9M2lH49EC/3Zk7+B66l0am2H2j+blGyrZFJztfplskIdiJivJst/KynQJeQqPRz0WOarP4XOajPeujYPTnPPnt7FrCp3CMTxc8sjW/du5uj4Sm83Dlq2ZFL6ju5i9/wU7mz78kvKJ8S2Tm7Zlects7ZpztcWV/Z41ieF6OnDmo0QnfES6KaY591BqqGaztWRsKdExgi2yywhV8/1Ft9n+zMgm4Ww320+Yw/WMYTn/m/NvNpwXZXCUNgFnvy18zh9lbqTzuh99CN555zyDbJadtYYtsEUQxnaH3Z1EkmDG3Us/5qnx4215EnEIhU0XG+JL76F71rjhSJXGvI3clguDzt4DbHvM0VjTx6s/X/VRXdCSVP7xSzlPOJ69penr+Ccl9KLY3dyXxnn43OUgyUAucvGhbIurf0RPIHRICw8OH3yAdVdd14CzUUPdMyIsbZ5LTvY6VNpoPP8UIKgZX0+PDkOXkrjp230en3tRE6dTqzn2d3egwyWuI7KVXaaNthZZrLXeFIDDl9zasi1xPVV+/NznqjPxgbOV7sEIKQtWhpal0bRkMfn6RU0nzKjoJ70+DXKYo2lG0hwiE4NOiSdR9HrIkLT0LGWqt/PVlFJUPOoKZxcvRzbsldW6bm/z+eeYQYsXbAGWwp3hxQdXa390n5cB4TFhb1+4k4Xb+U84WnRs2OV47FH9qshoJi35n86hEWd7rytkraGCtGSx4unljxvfc4JfjuItOAcStyjPJ0OGzdilD+LN2biHurwQoKFB92ZVf5cLd1h3uxdLbfiMV4YSbOcH7na4Tfd10klpuz00BNt9Ufj1YRPPeZ8GeCUhL6G36HKhd8EiWlI242Xq2IGb5KzwU3h8OoTSojnAtJJnONriALIVwRVvH3LZd1z5v8/Lp98S55crz6S9xNwateTzzymlp5rxl3vEwVtQMFuTW2Xn7ln2HOs68lSd7gD93fA8wB/utKYypjEjD0+IMNvnf2dSZeXSh5T20H9jv3JHjth0PwtsEYfn4jea2fuCNZO9m/fomO+73rE+Tr/UU1ZNwVLSmIBadIV8g1ACu5u4inI8R2tH5QqbXJuLLROrJLBAJRYvA1+yGy97nDd7ep03Uj0JapRPRTM0dCbWa3BPTp8/fNidSXcga4OukCpp/CQGHJzswXtpz+Webu/le5mBm/itQ3fNHDp855nDt8BQr0/hY/IP+PTMxUywrpBTSDydct58lfM0PE5z1hEPLj9M3AHuZbee8zI3u7s9N696E9ZRvjmShrnS8U692zaMoXs9bnT/dp0RaakQGXn8FGxRkVHAs/awRlcrgY9DW7+00tHv/LITBMdKHCCxPPc6/XxRUKH8xvZAd66NdzgGH23QjXnxuocdrz9IKD+Zfwba8NWJe+4RaPhvTGWx4meAXwldoC5mcprmsongKc8Yne45bvT2rI1L2dWOnQrekalz48k9d+SI1wAXSm+HzY+KprxqVbvNWxpM12HTq8Ipn3Klzk6qktXSnyXeaE8HNQWdrH79ujBO586tqySbQAfbed7vupXodN1M9bU6htUJqGcz8WTKWfNlzpOWzT1QYis0qhXNlUJG8KNQSL8LFMadpHq/g1Ef0KkDH8e5bXyguWlicOh/9R/5j7qaUJXNSP23r0fu+9/2w8+8+uKMi6q0gl5o0ckS8mKbe8I2w4XjgfAi8ndd/h8vXeePHttL59jR/IcE+DiJxHBzcEuhPodVJBRIaN39uqkMLYUplRSmzQDz2AfPJhe0eedoesgWd6Mc4aGIInVfkHtxKIh5D8YGh2Z6UqPe3MO3jA4x7NudfSTXszgQMkRPdYEp+nWO5RLBAYfZjXtF6CCTQqcEO3xdsbjfn2pLGz9xANiXVnC8G56gh/wxbwoE3h6LdcdDV1mPX3W+dBV6IEbW7xT/Szegx26AJcNvyxoIfi1ifSVyZ/WXnQn962LNdQFheeVv0V/3Ub/vc1T+sgWojL+M91rM/F7HBJjjcbW4MEPUGnw9u/W2oVVuOlW/0x5M9LeGc4pdPjPnm/IqnqraVsLFyta+sNxXpqgGanuKNimpZWn6z8KOEq6Wa4zToaf/n0JqMFhT8YA9lRh2eLHm6tugwVq+BItJxV1E0dskt6XDUk/xf6C+kOsDxTy1pdmhKXw2Uc7bUq6q9+b3zVO5KDUaoMBeNuKueEGZ6XOVf5xtgK6WVcv1CYVgmGGEw90Kt8buj4fDzttJv1Pr0I5CYGVbkigybLfLhtO7ggqO+1a46NWmGoQJxEKNgTizb22SXu6fDAEV29ijEA4zjGA4odArgtVXIYPt43IXF75QUMHXGIuTu//bCdxs8w6FapA0okNDSmNco5n/Rn/H+Yi3ABqekrevKTRScxRj0ImdGodK7OZX+6X2xpBdEuDXeoT1lXa6sjXvlWlXPgGGTW1D5aN2u3xnUmnWd4rF3QbOp6Qw2mITmLkQvcw84qxqHZqHOU04HjCByYxepG9fUWHBNHJ65hByMAOk/RXf7041ubJCx51+q9HDcgdrEEO3QrTdNrp/eutoCb9rOLItodJ6GIzCLpyWCbcFAj4dYEBsOuiRAE/WlBwIN9mcespoMlqNeieggs0INjw0bgfmb88dka7gDKg82rbynzJT69+rCdHbwLrtRUDg5zGaenmUqRBLHdVPE/2LuxtjXZEOW/D0qanTwdsFGkKHB3udM+eFsnLpM1kOHzQphvnh7ShlG1Img85BI9uUFO4MxULhUIfTEYaMtWKga313tZS7ISxWq+aWF1WJunkiObGjt8DqlhXNiax3TNzrAe3dQctro+7WnkDxCrxmLRIAmm3YhqqH7TTk2AeMQTcozINZ+VafUK2Oi6Rd+qJ3SX60jWqw1HxPf6XQBYtgfECyQcTKawxKtbg90uP1RbrtVHOX39fcvXNdzzyNx4yq6QH+746UV0JM3STC8kb+le3fX0HKCvrveNkG1tWSagV5j1rf5bMeToKulPKzswiHexTGMNi+dAQ1rfaR/vMY5uzx1SJlWJXNH6FrgcY9MeqaZ7b5Sa7+oGPTlw1bl0/l9OBxayC01b5QT02ryqUiWXHRuk/H9S/Xp2s0YrLbDpZDmjzYRGq1UTKoUDdorYhIRshQymgwUTYGFQQ7+fqm4bBdQlglqdBHVHW5rV4pCw/UmMC7nDtDL7UgrZeoS9PIqUdPK4BkUXSgt7HD5tSbjHqT00I4bYQIeL+sAtB9knn5L+iFv2y/heDZm6Rj8gu67Xbh3bGu1bftN8jG2W+oo/ch88GI7sGOy58tRmEi2S279xfdVYh5mLJXdDLDwrzxBeu7L8z/kg17VzyvApUh/pgPfTlupw8NmzH1J9A70JZRmwF29fIkvOJS6RY4kLF2z4acK37lbl1VnVgjrBvLQ5D63NyHlxaO5y3yIMXL/ODFuMpNY5hPT6Vy2gjCZVM2FB+tqDxcXHxnZcXdwMgeX/vyN09LfFUdtBJ3O2dOn3Gecbtcp2dm+HsVtGFvNH16DLL/PmN+8wYG6o0auUhQRhSKTSh21+Lbqfnt+wZ7sDauwCni1oVEgryVi68QAGX3TrYs9FtYQgeipwI6RObWafvQ7TJSVQ9bUQy1yVJFpnkixBmr1KhbK2BrvVBmF6+AVJmYVyOT+vp4oOPxWelsliWzD+t7fN9y9TEIIOyuyfYFHgsEexRaxuXUkz6XiWvLP4dXXb5BBFf/Cz3g7d47Eu88sBcE2Lt2PHHxzZ0ft3qGnMss5qUGriAUmoJmqM9CfDmeEIja1IQ4kRAZcJ3HrdNGvWbCS0qYSDs4NPDKPZ1a1fk2MLKN/dVSv0xEeJFV0P5xLp4Qptu34IQENNBCrsz2OJS8UhcSy9r5fdVGjSlIymTETZw3DuMWBQyTwjH4AAESdmh7YJnHmgnr66URx+k5N6j0YD2qbquHo0pclIiLNbsOv/zFK5PPrhzUuy1z5XPJQFCHu31ajc8GGtkHt738zdPEN0PeJjwcnjl9JvzhhyKnZ2b0/wHAko9cxyD7DzNmDlAa5XKBoJQoFJOoGqPxhSQ1v213skvdyoWdIl5dSADnrFx81zQddj8eRpFfzYnNYafIfp7Vo0zjxxo8TOp61HORHQbRdEGy4tbxwqHlq69s3vRKsrxGq9LIcBlvA88+FJ37Rn1H/zv1XxL+pvyBp2GRjC+jPz44dXXuhl6fHz+P47hWYEGLzxUV/7Ju9YtqTS2vcN3KnK0bOf12OaIXy8Xausrcibr/+Ss21VGS/+K70a3NJo87UJIITzh4rHzO5UA/O/fzuTd1g7XbavNW3cgqrIrFpqvu5IIOdtD7snO2iduRk73dkOaLAtFfFuWRdNqifGXOtr1vMOyBnfPIDzF44ZfSTMEejunC2/IxpFApI6ofyU417vREVZHSOjPMrTZ2yrg1D4qG7qitiTnxXLsLTOffUaeQw94oGpUtDbyZiUI7gn83izduFG/mbBQlvJkj2og5mzeK6wZXjHCRlKmXW5c2561QNuWZ8ufTMSz2Qt7Npg3ZIbvkgSel4WIPLCPKCWAu+roWGcy/rwNJ3oy0V3N/LPKwrFY9u/GxYyBLfEpo8DSYZP+5vAE4C1auW/nX0UB5g/AZGUawJRgoodS/q0EJJjACWA+7EBd45CJCoX/takH/RRha6cHn7FiC/6X0gvWnUS/21/al+Bylh5Yzyn93tSj/klMgeVHtyCtW1c7WPJ+CKsD9/GO1JagjX6VUnq29s4EreAP6o1cwW3MMBTmn2zJP8ITLjYNHY6zD0TBP7onWOc/VBKdEhRhMufjuG2RaPY2AnFMJqQb/fAdIFtNikFObt/JJkhwDWOt1xHg/1h74drGsf24DR968I/B/CtFCMKru6IdV8WdHgui50d6HJO2hS7WDYdl+CykZa9fKud0hiMKLuSJnfVUURZ18OSLu+lOGgjDsnIBpqIogbt/Ba2Rix5P5kUuJducdt6htJeqyZQKNWoSJNGqB3OA06A0uwEtv48JuibDWQBbuhrySAo60hO4PR54lHlZqxAKYlIg+HLGO9GK9XRL8C84di1eukDPjIv6xYWSwqXlkII6963o3fCIC6j5jskrlhIS2+eImGWW0N/DLZNWilNFAz2K7tbaEr5iGVqRkxTWwqaUMbTvQxKbtKbATVqHm2opNAi6SOh7oyqRpQXG5+CCk3xRgdkfn93FbVztHlt+b13U5jyPgydJA1nznnfKBAfmdTqeQQPJ4TlHsUGnH60KhuglCWzeuRNNaYoIZ40pKAskifBfsruM3oSp+lO+rYXkYz9RiDwuKC8WYS6/D3OISYcVjaRmGJoOdDxD3sfddUoNcnP+pCwpeXz2F3v3x0e+WbircvLlo0w7wRVJNjSEBZOwT23QwzoPivOC0uhZqrxG017LqwMOXytJLSjRlZU60tKxZWCop/FZ1cwMAnXuX9jegbg+ph1RtswBo2MHYouF9yaSTdPntart5Ycy9zPL/sGkttXU2UguDYOfUOqv14e+zttykLHoLdXNLVppqE3k9/MvvnywdpTdZ/DtBYvIPzp9omudgFqBR1OumJHCFrEGVnljpX+ZyIYZYW/M8JY6G2YnYIjOTIqERymAU8IpENeqMvlWBpYwftcba2xYGwA42OSBFhyCbXqyjdWI9ZEOTAzJSGilRMulKOl1ugmW2SHhBIFucQ+eIsxf4IxGb1CbIUFvTUNQdLQUJ6NfVlvn6ha5JZCe7j6flt7bV4sEOX4rBeEbOFeuM1oUMu/1v5JeFzvnKAuXL0J8EKDr0guEF2vk7ftjkeCcGDX2OHw8caVV74XZQvujLbuTDL9FKBKgw+jsKDk6tu8c6bulv0Xwf3b7tXx+cfbfNTv5nJUC9ivyO/PbUhQPUKHH3pWVx4rfXbEA3GskLe7A6KA+a/dD44SzKEmuvq90wjUL6Y3BOfqlmPbqek/dhy/3cf+RJAPx8/+wB9OM/wYQDr720/XKJS3cPeeC7OOloamycVaTeFQ2F1Lq6yko1jl/IlcETJ4Ye6pg7U3b5XLjzwop1K25K5zZHA0NPnol565nDs1A05EJw6wwUnG2GjhwDLTdv+zFqZzkFOO7r8IGCfWt7WeskVu/adZF6tcjyVdrsbO2qrE5gv40lqlNuWXdKu6IsdRFNfmbi36RquLt323BgRz5MfyKsSoDr7RL+RZLHPoFn6VWZi+Gt8V9UIH6YOaTHJA81defLfzKFyk0/U9KLXOyiFL5RmHkz8E//gB98fX8I8P/xYnNbgEeCAPB02+GnXOvEHpWxrrtdYucZtw6B1O9TAVt303bgC02jyRFeNHPXlQFw4gOJ3fV4Yk+NxLpudtUGP9AWfH0OFU76MvnFH3hij52xrsQuVX4f+GoDOO2og/mQgryQBkz0dTpooDEFhuH50MT1dPO64ro+udgrkz6AoezmJBjjurfE9Yz2usq6/qQJq3g6Ky1PaV64LEVPjsXeju282VVLfeuV74C0MftqcSpeey0+fKJ7VxPXM9nriutqJX0yVDzRvQ/ieqZ7XWVd7VAb1z37nqsTAEqdCTUhWtFOekNSw2NLC7x1oFm3lTT2erY9NNQCPEompZSuLF5/UByXncu44lzBdUXGFtr9doYOpcVHGNOALnSjB73oww3r5n8jtkvXreyml9/6JHa9oUBd/wEAaQB9/h4AIPYeAAPIxIbnT8tbme+Aj/FB+78SWbQ4AL7eOgKG85ZbWSVoWu+qQuuJLSwPJesthb9IUrypUyA9rfmgq0rsR3DVe4SYDHw1ZAEUcoLOswKAX+gLpqxtF8Y2XhjM3JCvRfO/4lrng+pTc8bWGgZiM4AvynFSARonbWsbtKAJxuzao3VJi2+Cr/3syuCrQHmbwgPSJfBVW6gSPTDbmDCRccVS224bibWGsUW8GnAVzBmGGOCtMcLGalZqtzJGXP3D5sai9PoqPo+sftI19Zum6NhvUkp0I8eRQceTKkVniAOzlvhfK2u3NTNP658c42oe1JbYAJzQu99TuV/7swF7x6togW+X9UP7/4pWfeYLoG5Af3+sNPz732IAT/4GCTPcaPFsFjnitG89CkCtkUh+4jRM2apQneZosVZpow7ouDq0poY0IyyzwhHWOMolnub9bnchTqJIRuxpzLwsS0tacyDX82OIMNGrqLq6xtVYc63d1W/qB4i2i0gLeQtpQeJIL5LkP+J/5ilERC47UGiRosPofvQY+gD6PCpHKdSNjon/ifNi05F1lB2kQ3Ducux3fMSxXU7KvFN2dbF3YF4sqX6ifq5+r/6uptSCK+8SXZfdgCf4g/hT+It4Mz6m/6rP622PwzSIZ4jPEnHioql49AEVrDg/4mx27g9mBza9XnuL60VX2DVmk96C1xhccT/ofsJ9xm11e9wR94Hw7XBpsOdb9TzsGfV4PWPRr6O/R+ei274V37YP99V8gq/rnyTPkDqSIX1klIyRffHP4//G5+Pr8bI/66/4uUCZepR6lfpN4HywRF9PP0u/Sr8n/W9aDDFMi3mc+UD26+wv2flsMfTf0P7QRngsHPFq3qL3Ee9785/mf8z/m1/NU+GN8KUIxU6wi2yPvZG9nb2XfZh9kn2efdUCbyPAIAQAONs9U7vduP2OW46IIhiB26Dp9+PQD/ckOhscbWRf+FXZLs7e3zBxvUV3KP9w9kK4Hz7pQfHFe3zpnHg1FtuCvbMP8cAKPz+g/OFwzLI1y+qUEh/xky8hX86gppGXWsNPZ+poWC3Awp6334fCFEEGvHLxqE/fCS4ELxXRATxGrU5EDYLld4dGV0XcNSzdiPE/+IKwtOslQBsSt6d37wvhgPDckDJm3+rlSiWVuv2kl+tPd7nUaVXlMSMB7j25BSxfGVAR1udH7WPZFrtx3RBTRAU9uzUGhF69qXgSbE1FAWlL5cwITPAaoUnGHEKzARiYsH0ZTfjRTSO5IzCa04gAkaHvSA6AHJGSFKwwxBmnhbycFwvZxCL2TpQyDOzoi8idEty0yQeELYB0YiljGV3PwcoVvaNY5bZuOmsx4WdfE2al4iufd2nYDIrb3fd30N/rWBZBgB6GcLytrpRTqVsTorpdN/PSiqrKobXaoQvKrhIMq4+75b30j9Q/xiXfhmMQMigAfun8GHtmHmThzlweBg+Ovgj+tGHMXMd8in4lAz0uT/Io9y6o7k2GIOJFh6mXjNuz8kh7r5FuDZiwhD58O4TdEEvNcYwJRl0w6IvDCS/onSwD1UhP8u+mqD89Wtxm8mN7n+FBFJbP874R955fegzvXrrWdyx54fSfXlA8GDz6h8wB4PEtwx6wfTefGGHyZhIo7mc0gBGbkUuDybmkqyhdl7WK/G9qqrS/2xVhTG1CxmMwa1smJ7FjvRyNnkCwfXsDN3JLMuDF81aha4LTzSLwUi4rPLgy5Wd/A69EcQmUp6a7gL+YtKV3lnAzGMFSec/j6iUDDK0yk9/76DeEHFSii72eNnDxP0+MBV4D0gVQL4N7ejcudNv0I1eXWk8Zp148kjjKOEmRu8XWKVc7u2SD2bZqTpNSyAEV9R4Ihn2zj7GzpwSeg4wiJmuAil63NvO2ndciD4UKK3aAu74Ah0x7XpLRD284hAPE+n5NogkkUMSktPW/KKB0AmrkKK7hliG/YQUXJAnMYQEQVzUHYcmbwYVNUnlmFN0xZVmiIqdS4/aRs0uskmgbgtDrWMCLjV9wBYYBS0nnrLLvnX0dpCesPw30PhKooLa7O26gcCwrGvK/Nl+SucvpSfaaLSDAnsuEz7LdKxqdQgcwDDzucfNrrsAm0UKA6PXebTXDAFfFyIdSU2DfkawWd5aDqQXBzrW5omgCRKAPDOwIaA0JjBPtrWQGL7OdMuoIwoysWVSnJ1VJYHBatxDhUQX+g4KTb5MJmNiA7heEu88peh1rhLyEYpZ3xy5sieiJB1du1fPqZyFGxscDVHYDO/oi0Kvr4+DhaPQ/I72T+ZW+/PJ7gvVmj6qPZIU3To/CX8fyB4J0dWP8eLF9ZfTUMGkUIPwaxKcF8fH10pH33nzjYVG6G7RhD3p57h08/3Y3hCYdnBbBfYKwZWR5GZjQAQ3F994IQZt0bPIuMDI8JiIErH38h5znc8Sv9uu+Bivv3EDfWxzrqSbb47+F3zPbXu8AOmaEbrwRVaIcZTAp0DWNb857YRVESOrz+iiqW1JDHcNg5DEETFN3G0U5+uB+c9aTA+DBu4s4OwjvF925puLQ6IcQTVUZCv9WTzvRrPZ6x/DiCOHkbFOTkZS/tkKv5y5OBsJOPXz+gOu7r8uq6cw3X0vZJc9meDswU1k87u9bXCqV9t8K2qIovaQ74nF2ddIQG48c+BlECYZxI2Ca3BVMvJbumH1wNMaQHZb9uUrBSKmyA7fbn1DdvlhvNiylPis7G/cbOGje6Zog9jE12GmMx7EeJMMhZzwzDYAwiF0ONqkvXq/vysQvSPvNK5pIIRT7xkCd/uFnZWO6ISL5yux0YMiT2O3n953FKTAO5O7JAgHmncgHPR2Zt0aTlKoaDbKwuqQcUpaXrzxUl5HjS5hD9jSsCOTb7RyumHEyMLABZhKPR2pfJnxw/TzbogHcidcvylzEAsirv/75T/908c7MgViQ8YhKjqwjCxcUrGPX66ukmW1J2AvnKORzKbgg7zYz6TLjTfOQkAlBYdOmaf/VwiWuZUUUTXPT1hMuxQbM3q9zrcNzrDJwFEGmP9uOXhOWZveI1Myvb9fMmmmXNgsQloXRojEMeUZWiTOME2DqCFW3fGJ2QgEuMEgIagO5q+YQGFBwVLO0ujY2DUskCk/DtPdDmY0gKjXf6NDnc6hSDb4pnlJaV0y7kB+40bhfHJG3cYvPLFjyCeV73BlTY3qSg+PkHoFgGCeaqqLp5Os+BLrdbGzf+pQM5C25yyGVqR5qPAfOp9MG+g8WzYxFLxJiOMQQcdQVVBTnJ5g4X4xzIT8I+nJItZcYMUG0SOfdQzxaABxfLvlx/P/Ks5ZRcKBz+LMdXbUAmIvc4eUn2wcmEmPSh25D0SZKL+4CLNQzO27/F34ypRg5c7bZnt/c7N5tCJWuvQsh8ubcnS5oQ3Zi8nUUVlU9Tty1wCrKAmq/CCZQ5DY1mzYPWbtujJiSNaoLy+hU2rdYNzA7O17X58VjFhKTCbm4mscovpSfVtynmrCrPlK9caMK7Wk0Im8jhKV+s6ttnbKj5WLdYAZrFAXYzC1eanIMpeFNnXAuUl9QyGDQVePEv3ERopbIYM+tSiup0yFbWpZQYl3MEDhtmN/Jes8/+tMLfFlKQFtaEgE/f+3x10IJnvJvHWoChS9o47O1K8fmNzBSZOUdkUupa7/9RUvZ5JdYkqxK439fAxesWGMaMd9nn7ucUQuAoT+wDel6aDXsyw0Msz0jdSgM47aXtVoyWQfdrghKU9JfBFI35u6f0yaGMwqV2bql2Uazvng7I3H9MH35tTgzDDBOy0QhSYC2NUM8frY2KccVyVRKXE7VLBn5ZuF+PBK1LGFdevrgCIubYgiNP5lqtUA2GpSKpJty3zjF11FFib0CB5OkUjIbg1Y0EqC4OIOE7xMMi1lYXOEFITR5YwoILiKPAzPQ2yfZFLfBgiw/5LJg4vUVYTdYtvq8yNWaKOd3l3vJREeUXDCm510VxOB8g/WgbkIOiMt4sSa0y0ShqNwSNaq6nZCivJ8mOLqVh1VdZ0/OoxYiuk4dW8Y1c8pCh+5XF9lUVsnnE9GULwhR4PEufBase6QttAsP6dWpgHUahRm6XVql09J0WcbGR10Dwg2Sx1ZIiYpo0Gq9qtD1pSVNGyJv2139wfvfsflJRl/egWDtvEg1zh2e7FK2TXtB0waOQAKPWC925/uWLEmzGyJjOW/0jLrIFoRlKNybTK6NrYCe7PGNNxpkHgO3VirU9Y184tO3o+XZO8H9ZKCvvgrds+9ezdOw9dtUndXBg+rRsZt6a/r9oAcdsFAYhVXsugKIN5pEIhhv3SNLx8dW7r5Jd//5RcGvLjr78TOPreIJFqEcA2PFxcJlYu2TvxN2P8kT9sUfATa6aVHfAYFQq1jRks2GtShKb/ce7j1CCnqzYpQjuz47AnbZjsZKYBTuAAhmjqLrfVg6JUomd8y6SAK8GlxrXbGUFbnNn1aUjnW2LplNy/Wy3vdBTChkeq4h5toXzDg19UMKDA1RAY4jrCvdnoQLFDC8BgH1wbDJOewl+gLum3rCCq7LPADvCE56NBBwHRAApegg3wKjmaCr4UB99N6d09OFg52ODOXZyL7cVd3TUbIoD9KEws3t3SKI0ikBfe4rL9qABTpRkYfGgKqn5s2rg+L0j99GU+MJZJ1feoFhbDdwv0Rf4NLXREjTSqkMma0UsFdFIybcJlolDZoanVdJeQ21FFjLTqyIefeuqjU4yPRUGpFE0UslQxfIftvvdIUYrSU46btaRAfwmJC7dXuyHNcaxIO+1kasUVxVKJRQiO1TEslBvmtU/kXZe9J18uYtKBEB0X1AsIY97yBLd+ghikSSCa7Alqnlpk9Im+l8vVnLTOkWHrW935ExiRZOkNqWIF8qoe7zbw8Pe2Wun1yDQd9bQGUSURcCmvzzbxlLXRbVUm0ipcqKQKPiKpaDuWaAZHvYUSDxbosgUndE6axN8i5hFAWSQK3GI80VWaGmVms2BOLNih9+S1FDwQnbQf97GQUpB9E8npEAxG4Q2rRqJNRxk6qYIndTOkcQlVS2Zph13cPjxIQoTINFanfu7K7VDs7Vn4CTsDOiSC/3tB64HHamAyOGUlBoa1eKxqK09YbTHrpuCuDm2Xzl+UpwNHP51s27W1SdKWxXVBQB4Tq6sr4pqXZNwqO2P+z02tmags/PV9SHdjTDQoFJWPBoMXCtdlcWcvbhor02TEchONDCSPotc1ZlVPDvmp4uHuh0pHeJirxZ0CcFw0jDBxp0tkDGaJyCGa56qtWsbJjf9BxqzmXfCiqxBCLRZwHIvsXzINI95L1fYi4StSWZ7l6r3DMA+ffS6osh6p/aoQfozB07ifxXDnJ3RCBMJA9CsvCjL+r69Lyo2pWEKglKyAUdW8CCY19ti0fA++ypVqv5G2AKbnwBEcuN0VrEgd+YnVnAeKZQxNFAMykgB09tbGfUcKopW1IBtmx/gv/tvj0GRmDZm9hHUBrGRFjDmFIi/lS9d+vt2avOdnr43VYdvHfslK8u6gQ/Cp1tKZmEE8HOgAecY7IqqMrnxkWnowjHpeR98balbTBfVbPZyZtuarf9Oh7UtMT/Qn0/eHAXeaTZ9KAqQF0NMHX9dvZ7uvCqyN3e5di9UXZErFiOACF8xN4J+lE9fJSUxzpF4WIxgR2PMM4GSeD9sM1rW5rhENGXUBCDDot/Z1DKeSOu+yYspWBMS28f6BaJP2YPNRqkkEcNV6Yq5su8EGJ4fZst4BjstSVPWt8G+GXGO9YNbh06i1sksQ+l29Ygx8ahCQG5MpwhtS+I8dMHy9rb9KGODyzzuJjzlKWRT/BPhU0GQAxy5t5anB/ysx3PvwyTAMDMsnHcEMdb0PFmELVmWOV5AnuBVMISeKawp8flMNfT7TA84V0hcapx6lMis/pG8xlogvwkST5fr7KIrBgppIIlWbwQvKQEr1c2qhP5jAlqUR2qLCl9pHh8KXnDupMlHuBmZ2UDpcmxRFqo1XMr/QtdpOBUQ8JL1Vqt2YxS13AgOmkFToIYTLzgsgUMPSOkrsi3am5piYm7jbbEiCfohoJHN26UVKmYM+2+ME2dxdP3T8msG+pLeEtgmHrdvUPHAVynLB1ECkAQLhn+bKKNVy0WfVwxexBXKG+Ac+EHh+nPpACfcJtZVkQ+6XUlOWyp9iBxWvLsbcpQ1aH83mr6DhbW6i3WrxBEVIiihq+VlcLHWkDCNVRXnQZdLQ3xcSdqvXN8cHeVNsW+7ExuqqHFd/+3oZzHk142nx6KnKCOT7m8s+nOivqgGg4Gz1DehHOapawJIpJR0UEdWOBfzRC4OU/HeqAX+3WH6DuBPCYUMbItMm63B5T+UocXT7Wq49mAug7kPj1+sJrI3TdtCgLCLDqDXYrDmDZ6ZBvwnWonzR+Obx8mPgcW07Y8UJL8MUK/UEYF4YSeP4uY7RBy2ag0r20zZmTUsE4zxNTnCrVNc6YDN1QzwQj0g7Aw/y7ghYNyB871LE+vfDi/Oe6wRtZmtd3mMNfvQ+s8WG2+mImm0apFb1XXp8GaPss7ztYvqhjvCIjg7+auXJGV+rp6UFHkndblQTBm2E4fmUQ5dn6kZZo78StrkFZCWs3RLuiYI6M/KsEmjpBss7atdYqLIDrxCVMbqSwH2IBwehrEIPnLv7i4c1su1OQ2w/wlEZdc+ZdfuZbNtelp1DZ38S9/AcBzHX4aWOAPNoq3gKkkyUn4i/e+CO6HnHSNoFlOBiSMey/oa05gC6jzhGTfUeLbqMBH03cO9YORJysdA9aBNZW8wrL45v1LdYpWyBq+uqwclN30too00EykwkTSFscwWFY5lykgWJMWbI9YYyCU9Jg1UBU9Tjscp5bUgeNxSQYbIdh9oqK5DLWSRFVWMZpJh4GxXp4/sDp5ljxQevY7CzzEuqygrm6nUllKUZvIXzOhqZ6nMgdqzzg871lnuTxwuLBSa/ysFxZq0JHPTSiGRlxNGF4mbfsEMNwb3VUE/f4uGdDrhb53ILCz5Nu5ctzpCPq6qh7XbWeneiOp86Mu+KDwTgycFYSX5hSPsKxKw6brvELWavWqkDNVQ5X+ssZAu6qiRK958iCOqqqE/Xux+QBjKVcbe6amIAk/jPjrjjFLgOxUc6lsHueaTLNJxpXaw/hsm2WzR1/DSkdPa4oYDwV9pJ/EBqY0n6uEracYVXcTPoHbuWfX1TqWtDCsrgLeSqYHk2HcdtVPwm7fVpH5v2y16HSLatKYtLW6S2LsZ8Ld4wAd/v0JX6ut3VBcAmJnIMdxrogML3LuTkvXOoRpugVYSB0mBYHzZDYZliU7gDXUdJgawhoNd4BLUw7nLXkQqbhDdtsyLGRt/lfWPZIOb6s+dLmlWRhfRAcyGeDFQyZ9S5uUhkzwTesiWsS0MsPclsvh7+z7GWzyC4uL8SYNzcyUeXHoHZtt/MXzed7PnxsPvIGEBCMvgBG5i4xTdJE10PWeRbgQfO9g1O0XDKiag4UeLOeHHqjvCts7P4xo0JLMRPclogDqfuefGxnMjMxV5HQajS+8luRCWXjv8Qv/Am5bfit6zmELJFxsm2huqI33v3QFCBtSdAcPU7FjObxifJbZR1Okb/SvPtSqz+A1c1cHV6KUDJDuUrnjqkCwH0ThCh4cAaNwzTp5KG9IQLagrFmgHyCS7VjZlLDVZb9fwiWpWweOeI/uEsPawbp4RjwjN/DiHZSytcbUAmiCGAqyAvebuYIlzogiXfGlnNgfDtsuogEsDKeKEhQG1PriWjJTIVnZF/Ipr1pdv8YXlOJAMBYO+TH7qLuSy2dXurLYRKGmv8v8TfFcV7PCCv29T3Ptibk2xJfnoBmd488Wb14MRNxWL7TG46Gq+qKzLY/hpGwqVRx/X7lLeDxbZzDct/a8l32+onCE5QbMvyn5eUXmecU3BfG02u8HNO0vScp2bLnTFsXlVsOq1ynKdu6Tk+nUxTofQL2MTacXr1ii5rlkew82Om2ieCE3aP60LQhlxQL3FjRTxUGGSaU282znHFiOx88/DyUiyRdF9Uo9n86S+w8id0RIIK/JT/OMyujn7o2ObPUP4AaZdMdSPgiah4rKyfEB/AaCuwaYSjyxUpWB0SlCC0Of7L0gOEPllwo/sq2g4iGzKjqISdpkXjT2winfp/NBnzgj/Wy+X0kQx0E6Sq+hy604s56EJ2kGhf8Bnb1DJ1rEpCtd+6KOPOm6liNeDi38qEBKEQlShnYvUeegMCcIYZxveLGYLGlGSttSKG5ugznn3P5AREdzR/ah0J+9V0j+GK3G0B0+uE1DMGyAI8MOcAyTWZCUzbKOy2azi5umysqq+YC2Pgz0sAW4BKjUpw0/YDbZITDaJe+NEjQruH4dYnKChw+UStKuxcViP/de8/9TTOJxaj1fD/e7SS17OhtQx9xeZ0A6/G+KYpfbBj2Oup6QRV7a4wDgn6GSW8CfLsp0MwqPSsDXkQnwB4AgI4zYfotr9YGnYC9JjtielHmUMR5w2Q8b4B2Y9RdnhPbA7KkKTXjDToRyY4uQYBe6EqPnbE8QEB1JomKSnUKqbhPdt4hx/5KescfAy7mYqvlx3nbIszUNzh2AzGvDbPw7LCa8Y4nhTBJK3VYHbYiG4xbepYF3RVdPCF0QXOtSr0aNa4btCa9ifr2WxTVx6AwfJmqVighk92QkWK80Glo0+rsH27YBAqx8sz13z4eVu8jas64iR6gTAED39t8+AgDo6fP3kP6h14uzvw4AGB2WRb+Cdxv9pgEuxoYXV9bdTFJWNDCl1OyfoyhxlBi0oUIcRyzNz3DY2+WyrjRmQkspKKtpVYF9mKFjSFJFoOY0CexZdj9dm9BJLRS4YHBoKt/qGBz5iqHZi1/JIgvKaRA0WwkpGCRtWwAvqh9Q5XaUUpMQCUO6XIYGoBd+OIiDmWhF3AJ1dlL4YQamolRpbadg2sstXt7+LCT9QzV/amNHd05jT9dnaKRmK+2m5imO1eIOhkxDbs8+Znt8S8nXwpRfECcGs3lZA6qiKWOnYKVoJST2wmVTC+RBDETGJfXM0aBzR+RfPXPE/6izCeW+PzDYvHKmczsKKH8FHX0dagaVTbk/pojk6KQSTA9PDhUQaiDqobKIw5qNa04wu2ZNgPulgQBb3l17H/osY3iuQxx7IdAXFP4RGQ6UaUV9jkASXrpSCMwdWwqhajItqY1k8sFKqqWgWDudhpLtGRlKJxaPptQ4iSkckbkOvzyFqtERu8mUWwjb6qdj0yoawlOMh6w6DIdPEppAU6kodmpenobOlvIOLYCZ9Mi5Sk465dsbaqc9Zn9amdmkq+Ep9sDt0PYnjHgSUUK+yIrfEjqGQI0bAGz1f9OEKPymcdv5oonQa/ZSTbQA1Y0MOdMqBCAQB00IWNqD5iyk1FE2USAS0EQDn1jxe2IAY9VzqpYjQaUy+fX6iQqUKxYplfJNjXImwiKOU9FkBY1OquuKxRQoYwg8XdXzORqEK9MkXR1eX6xSBc5wEdT84H3HMQzGSZR+FgbJopAa6eVq9au43MuZRJWqyqA6M5xIajcjcDKggiMMaXNnWKlkJXlXJl4NZ5BKh8Y4ChNq1lWrMMqw5VGRYp2qx+SKkDfr8goZUo3S2gZVCg7biMKQ7+5G+qOLpRei/zsMWwEAAAA=",
    "Funnel Sans": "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",
}


def page_html(data):
    faces = "".join(f'@font-face{{font-family:"{n}";font-weight:300 800;font-display:swap;src:url(data:font/woff2;base64,{b}) format("woff2")}}\n'
                    for n, b in FONTS.items())
    return TEMPLATE.replace("__FONTS__", faces).replace("__DATA__", data)


TEMPLATE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Drainage sites</title>
<style>
__FONTS__
:root{color-scheme:light;--page:#fff;--surface:#fff;--tint:#e3f3fb;--ink:#1d1512;--ink2:#64574f;--grid:#e9e4e0;--axis:#bdb2aa;--ring:rgba(29,21,18,.12);
--s1:#0f62e6;--s2:#f2600c;--s3:#00a383;--s4:#a03bc4;--warning:#ffc21a;--critical:#d92f2f;--sky1:#69c0f2;--sky2:#d9f1fc;--hill1:#a9d3a0;--hill2:#7db870;--crop:#4d9434;--g1:#2c7434;--g2:#4c9b3b;--g3:#8ac653;
--dirt1:#3d261c;--dirt2:#63402d;--dirt3:#7d5239;--dirt4:#543a30;--pipe:#f3eee8;--bore:#24140e;--w1:#4fa8ff;--w2:#0f56d8;--deep:#2b1a13}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#17100d;--surface:#211815;--tint:#1c2a35;--ink:#f6efea;--ink2:#b8a99f;--grid:#3a2d27;--axis:#6b5a50;--ring:rgba(255,255,255,.12);
--s1:#5aa2ff;--s2:#ff7a33;--s3:#16b796;--s4:#c678e8;--sky1:#0f2238;--sky2:#35597a;--hill1:#2c4d4c;--hill2:#24423a;--crop:#3d7a37;--g1:#1f4a2a;--g2:#347039;--g3:#5a9c4a;--dirt1:#2a1912;--dirt2:#452b1e;--dirt3:#5a3a28;--dirt4:#3a271f;--pipe:#cfc6bd;--bore:#120a07;--deep:#0f0906}}
*{box-sizing:border-box;min-width:0}html{scroll-padding-top:80px}
body{margin:0;background:var(--page);color:var(--ink);font:16px/1.5 "Funnel Sans",system-ui,-apple-system,"Segoe UI",sans-serif;overflow-x:clip}
h1,h2,h3,.brand,.big{font-family:"Funnel Display","Funnel Sans",system-ui,sans-serif;font-weight:600;letter-spacing:-.015em;margin:0}
h1{font-size:clamp(32px,4.6vw,56px);line-height:1.04;max-width:18em;text-wrap:balance}h2{font-size:clamp(26px,3vw,36px);line-height:1.1}h3{font-size:22px;line-height:1.2}
p{margin:0}a{color:inherit}.sub{color:var(--ink2)}.foot{font-size:14px;margin-top:10px}.sub.p{max-width:76ch;margin-top:8px}
.in{max-width:1320px;margin:0 auto;padding-inline:max(20px,2.5vw)}.band{padding-block:clamp(36px,5vw,68px)}.band.water{background:var(--tint)}
button,select{font:inherit;color:var(--ink);background:none;border:0;padding:8px 14px;cursor:pointer;min-height:44px}:focus-visible{outline:3px solid var(--s1);outline-offset:2px}
.bar{position:sticky;top:0;z-index:5;background:var(--page);border-bottom:1px solid var(--ring)}.bar .in{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;padding-block:10px}
.brand{font-size:20px;margin-right:auto;padding-inline:0;display:flex;align-items:center;gap:10px}.brand svg{width:26px;height:26px}
select{background:var(--surface);border:1px solid var(--axis);border-radius:22px;max-width:100%}.seg{display:flex;background:var(--grid);border-radius:22px;padding:3px}.seg button{min-height:38px;border-radius:19px;padding:5px 14px}
.seg button[aria-pressed=true]{background:var(--ink);color:var(--page)}
.flags{list-style:none;padding:0;margin:0;background:var(--warning);color:#1d1512}.flags li{display:flex;gap:10px;align-items:flex-start;padding-block:9px;font-size:15px}.flags li.critical{background:var(--critical);color:#fff}.ic{flex:none;width:18px;height:18px;margin-top:2px}
.hero{background:linear-gradient(var(--sky1),var(--sky2) 460px)}.vh{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}.hero>.ground{padding-top:14px}.hero .top{padding-block:clamp(28px,4vw,56px) 8px}.hero .top p{font-size:18px;margin-top:14px;max-width:78ch}
.ground{overflow-x:auto;overflow-y:hidden;position:relative}.ground svg{display:block}.ground svg text{fill:var(--ink);font-size:13px}.ground svg .w{fill:#fff}.ground svg .n{font:600 23px "Funnel Display","Funnel Sans",system-ui,sans-serif;letter-spacing:-.02em}
.site{cursor:pointer;outline:0}.site .hit{fill:#fff;fill-opacity:0}.site:hover .hit{fill-opacity:.13}.site:focus-visible .hit{fill-opacity:.13;stroke:#fff;stroke-width:3}
.time{background:var(--deep);color:#fff;padding-block:16px 20px}.time .in{display:grid;grid-template-columns:auto minmax(0,1fr);gap:4px 18px;align-items:center}.time .sub{color:#d8c7bc}
.play{width:52px;height:52px;padding:0;border-radius:50%;background:var(--s2);color:#1d1512;display:grid;place-items:center;grid-row:1/3}.play svg{width:20px;height:20px;fill:currentColor}
.when{display:flex;flex-wrap:wrap;justify-content:space-between;gap:2px 20px}.when b{font-weight:600}.track{position:relative;height:46px}.track i{position:absolute;bottom:20px;background:#2fd0ae;border-radius:2px 2px 0 0}
.track input{position:absolute;inset:auto 0 0;width:100%;height:40px;margin:0;background:none;appearance:none;-webkit-appearance:none;cursor:pointer}.track input::-webkit-slider-runnable-track{height:4px;border-radius:2px;background:#8d7263}.track input::-moz-range-track{height:4px;border-radius:2px;background:#8d7263}
.track input::-webkit-slider-thumb{-webkit-appearance:none;width:22px;height:22px;margin-top:-9px;border-radius:50%;background:#fff;border:0;box-shadow:0 0 0 4px var(--deep)}.track input::-moz-range-thumb{width:22px;height:22px;border-radius:50%;background:#fff;border:0}
.one{position:relative}.flow{stroke:#e8f6ff;stroke-width:2.5;fill:none;stroke-dasharray:7 7;stroke-linecap:round;animation:flow .8s linear infinite}@keyframes flow{to{stroke-dashoffset:-14}}@media(prefers-reduced-motion:reduce){.flow{animation:none}}
.one .facts{position:absolute;left:0;right:0;top:188px;pointer-events:none}.one dl{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:22px 28px;margin:0;width:54%;color:#fff}.one dt{font-size:14px;color:#ecdcd1}.one dd{margin:2px 0 0;font-size:clamp(20px,2vw,27px);line-height:1.1}.one dd small{font-size:.6em;font-weight:400}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums;margin-top:22px}th,td{text-align:right;padding:13px 12px;border-bottom:1px solid var(--grid)}th{color:var(--ink2);font-weight:500;font-size:14px;line-height:1.25;vertical-align:bottom;border-bottom:2px solid var(--ink)}
th:first-child,td:first-child{text-align:left;padding-left:0}td:last-child,th:last-child{padding-right:0}.sites td{font-size:17px}.sites tbody tr:hover{background:var(--tint)}.sites th:nth-child(2),.sites td:nth-child(2),.sites th:nth-child(6),.sites td:nth-child(6){text-align:left}
.lk{padding:0;min-height:0;font-weight:600;text-align:left;text-decoration:underline;text-decoration-color:var(--axis);text-decoration-thickness:1px;text-underline-offset:4px}.lk:hover{text-decoration-color:var(--s1);color:var(--s1)}
.vs{display:inline-flex;align-items:center;gap:8px}.vs i{width:12px;height:12px;border-radius:50%;border:2px solid currentColor;opacity:.6}.vs i.on{background:var(--s2);border-color:var(--s2);opacity:1}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,290px),1fr));gap:16px;margin-top:22px}.mini{background:var(--surface);border-radius:18px;padding:18px 16px 12px}.hd{display:flex;justify-content:space-between;gap:8px;align-items:baseline}.hd h3{font-size:18px}.hd .big{font-size:22px}
.wide{margin-top:clamp(36px,4vw,56px)}.lg{display:flex;flex-wrap:wrap;gap:6px 20px;color:var(--ink2);font-size:14px;margin-top:10px}.lg i{display:inline-block;width:18px;height:0;border-top:3px solid;vertical-align:middle;margin-right:7px}.lg i.d{border-top:2px dashed var(--ink2)}
.lg i.b{height:8px;border:0;border-radius:4px;background:var(--s2)}.lg i.r{width:10px;height:13px;border:0;border-radius:2px 2px 0 0;background:var(--s3);opacity:.6;vertical-align:-2px}
svg{display:block;width:100%}svg text{fill:var(--ink2);font-size:12.5px;font-variant-numeric:tabular-nums}
#tip{position:fixed;pointer-events:none;background:var(--ink);color:var(--page);border-radius:12px;padding:10px 14px;font-size:14px;display:none;z-index:9}#tip .sub{color:inherit;opacity:.75}
details{margin-top:18px}summary{cursor:pointer;color:var(--ink2);min-height:32px}.back{padding:0;text-decoration:underline;text-underline-offset:4px;color:inherit}
.contact{--ink:#fff;--ink2:#dccbc0;--surface:#3f281d;--page:#2b1a13;--axis:#8d7263;--grid:#5e4333;--s1:#8fc3ff;background:var(--surface);color:var(--ink);border-radius:24px;padding:clamp(20px,2.6vw,34px);margin-top:0}
.who{display:flex;flex-wrap:wrap;gap:12px 20px;align-items:center;justify-content:space-between}.who b{font:600 28px/1.15 "Funnel Display","Funnel Sans",system-ui,sans-serif}.acts{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.btn{display:inline-flex;align-items:center;border:1px solid var(--axis);border-radius:22px;min-height:44px;padding:8px 18px;text-decoration:none;color:var(--ink)}.btn.go{background:var(--s2);color:#1d1512;border-color:var(--s2);font-weight:600}.btn[aria-disabled=true]{opacity:.45;pointer-events:none}
.form{display:grid;gap:14px;margin-top:22px;border-top:1px solid var(--grid);padding-top:20px}.form label{display:grid;gap:5px;font-size:14px;color:var(--ink2)}.form .two{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(min(100%,220px),1fr))}
.form input:not([type=checkbox]),.form textarea{font:inherit;font-size:16px;color:var(--ink);background:var(--page);border:1px solid var(--axis);border-radius:12px;padding:10px 13px;width:100%}.form textarea{resize:vertical}.form label.ck{display:flex;gap:10px;align-items:center;font-size:15px;color:var(--ink)}.ck input{width:20px;height:20px;accent-color:var(--s2)}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:22px 20px;margin:26px 0 6px}.tiles dt{font-size:14px;color:var(--ink2)}.tiles dd{margin:2px 0 0;font-size:28px;line-height:1.15}.tiles small{font-size:.6em;font-weight:400}.tiles .sub{font:14px/1.35 "Funnel Sans",system-ui,sans-serif;letter-spacing:0}
.note{display:flex;gap:12px;background:var(--warning);color:#1d1512;border-radius:14px;padding:12px 16px;margin-top:14px;max-width:90ch}.grid.two{grid-template-columns:repeat(auto-fill,minmax(min(100%,440px),1fr))}.head{display:flex;flex-wrap:wrap;gap:12px 24px;justify-content:space-between;align-items:flex-start}.water .seg{background:var(--surface)}
footer{background:var(--deep);color:#ecdcd1;padding-block:36px 48px;font-size:15px}footer p{max-width:80ch}footer p+p{margin-top:8px}
@media(max-width:820px){.sites thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}.sites,.sites tbody{display:block}.sites tr{display:grid;grid-template-columns:1fr 1fr;gap:10px 16px;padding-block:18px;border-bottom:1px solid var(--grid)}.sites td,.sites td:nth-child(n){border:0;padding:0;text-align:left}.sites td::before{content:attr(data-l);display:block;font-size:13px;line-height:1.3;color:var(--ink2)}.sites td:first-child{grid-column:1/-1;font-size:20px}.sites td:first-child::before{display:none}}
@media(max-width:1080px){.one dl{grid-template-columns:1fr 1fr}}
@media(max-width:620px){.brand{width:100%}.bar{position:static}.one dl{grid-template-columns:1fr;gap:14px;width:52%}.one .facts{top:180px}}
@media print{.bar,.back,.acts,.form,.time{display:none}}
</style></head><body>
<header class="bar"><div class="in"><button class="brand" id="home"><svg viewBox="0 0 26 26" aria-hidden="true"><path d="M0 9h26v17H0z" fill="var(--dirt2)"/><path d="M0 7h26v3H0z" fill="var(--crop)"/><path d="M8 2h10v24H8z" fill="var(--pipe)"/><path d="M10 4h6v22h-6z" fill="var(--bore)"/><path d="M10 14h6v12h-6z" fill="var(--w1)"/></svg>Drainage sites</button><select id="site" aria-label="Site"></select><div class="seg" id="range" role="group" aria-label="Period"></div></div></header>
<ul class="flags" id="flags"></ul><main id="view"></main><footer><div class="in"><p id="made"></p><p id="note"></p></div></footer><div id="tip"></div>
<script id="data" type="application/json">__DATA__</script>
<script>
function start(D){
const $=id=>document.getElementById(id),NS='http://www.w3.org/2000/svg';
let site='all',days=14,F=D.forecast;
// Past precipitation: P[site id][day number] = inches that day. Days from `now` on are partly projected.
const P={},dn=d=>Date.parse(d+'T00:00Z')/864e5;let now=0;
function addRain(q){if(!q)return;now=dn(q.made.slice(0,10));for(const id in q.sites){const m=P[id]=P[id]||{};q.days.forEach((d,i)=>{const v=q.sites[id][i];if(v!=null&&dn(d)<=now)m[dn(d)]=v})}}
addRain(D.rain);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const num=(v,d=1)=>v==null?'–':(v<0&&(+v).toFixed(d)*1!=0?'−':'')+Math.abs(v).toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d});
const day=(h,o)=>new Date(h*36e5).toLocaleString('en-US',{timeZone:'UTC',...o});
const iso=(d,o)=>new Date(d+'T00:00Z').toLocaleString('en-US',{timeZone:'UTC',...o});
const stamp=t=>t?new Date(t.replace(' ','T')+'Z').toLocaleString('en-US',{timeZone:'UTC',month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}):'–';
const icon=k=>k=='critical'?'<svg class="ic" viewBox="0 0 18 18" aria-label="Problem"><circle cx="9" cy="9" r="8" fill="var(--critical)"/><path d="M6 6l6 6M12 6l-6 6" stroke="#fff" stroke-width="2"/></svg>'
 :'<svg class="ic" viewBox="0 0 18 18" aria-label="Warning"><path d="M9 1l8.5 15.5h-17z" fill="#1d1512"/><path d="M9 6.5v5M9 13v1.8" stroke="#ffc21a" stroke-width="2"/></svg>';
const valve=v=>v==null?'–':`<span class="vs"><i class="${v?'on':''}"></i>${v?'Open':'Closed'}</span>`;
const last=Math.max(...D.sites.flatMap(s=>s.t?[s.t[s.t.length-1]]:[]),0),first=Math.min(...D.sites.flatMap(s=>s.t?[s.t[0]]:[]),last);
// Whole days, so that every day's bar has its full width.
const span=()=>[Math.floor((days?Math.max(last-days*24,first):first)/24)*24,(Math.floor(last/24)+1)*24];
const wet=s=>{const m=P[s.id],[a,b]=span(),o=[];if(m)for(let d=a/24;d<b/24;d++)if(m[d]!=null)o.push(m[d]);return o};
// Forecast days start today for a forecast made in the morning, and tomorrow for one made after noon.
function outlook(s,n){const q=F&&F.sites[s.id];if(!q)return null;const d0=F.made.slice(0,10),i=F.days.indexOf(d0)+(+F.made.slice(11,13)>=12?1:0);
 return F.days.slice(i,i+n).map((d,k)=>({d,p:q.p[i+k],c:q.c[i+k]})).filter(o=>o.p!=null)}
const total=o=>o&&o.length?o.reduce((a,b)=>a+b.p,0):null;
const range=o=>o&&o.length?iso(o[0].d,{month:'short',day:'numeric'})+' – '+iso(o[o.length-1].d,{month:'short',day:'numeric'}):'';
function ticks(a,b,n){if(a==b){a-=1;b+=1}const r=(b-a)/n,m=10**Math.floor(Math.log10(r)),s=[1,2,5,10].map(x=>x*m).find(x=>x>=r*.999);
 const o=[];for(let v=Math.floor(a/s+1e-9)*s;v<b+s*.999;v+=s)o.push(+v.toFixed(6));return o}
function extent(list,x0,x1){let a=Infinity,b=-Infinity;for(const [t,v] of list)for(let i=0;i<t.length;i++)if(t[i]>=x0&&v[i]!=null){a=Math.min(a,v[i]);b=Math.max(b,v[i])}
 return a>b?null:[a,b]}
function el(p,n,a,t){const e=document.createElementNS(NS,n);for(const k in a)e.setAttribute(k,a[k]);if(t!=null)e.textContent=t;p.append(e);return e}
function svg(box,W,H,label){const g=document.createElementNS(NS,'svg');g.setAttribute('viewBox',`0 0 ${W} ${H}`);g.setAttribute('height',H);g.setAttribute('role','img');g.setAttribute('aria-label',label);box.append(g);return g}
function tip(ev,html){const T=$('tip');T.innerHTML=html;T.style.display='block';T.style.left=Math.min(ev.clientX+14,innerWidth-T.offsetWidth-8)+'px';T.style.top=Math.max(8,ev.clientY-T.offsetHeight-12)+'px'}
function chart(box,s,lines,o){ // lines: [{name,v,color}|{name,v,ref:true}]
 const [x0,x1]=o.x||span(),W=Math.max(box.clientWidth,200),H=o.h,wr=o.rain!=null&&P[s.id],hd=wr&&!o.mini?20:0,L=46,R=o.mini?(wr?34:8):wr?46:o.x?14:64,T=hd+(o.valve?18:10),B=24,yt=ticks(o.y[0],o.y[1],o.mini?3:5),y0=yt[0],y1=yt[yt.length-1];
 const X=t=>L+(t-x0)/Math.max(x1-x0,1)*(W-L-R),Y=v=>T+(y1-v)/(y1-y0)*(H-T-B),sf=s.depth||0,dp=yt.some(v=>v%1)?(yt[1]-yt[0]<.0099?3:yt[1]-yt[0]<.1?2:1):0;
 const g=svg(box,W,H,`${s.name}: ${lines.map(l=>l.name).join(', ')}`);
 for(const v of yt){el(g,'line',{x1:L,x2:W-R,y1:Y(v),y2:Y(v),stroke:o.level&&v==0?(sf?'var(--axis)':'var(--ink2)'):'var(--grid)'});el(g,'text',{x:L-8,y:Y(v)+4,'text-anchor':'end'},num(v,dp))}
 if(o.level&&sf)el(g,'line',{x1:L,x2:W-R,y1:Y(sf),y2:Y(sf),stroke:'var(--ink2)'});
 if(wr){ // right axis: shares the grid lines, and leaves the top of the graph to the water level
  const n=yt.length-1,k=[.05,.1,.2,.25,.5,1,2,5,10].find(k=>o.rain<=k*n*.6)||20,h=v=>v/(k*n)*(H-T-B),rd=k==.05||k==.25?2:k<1?1:0;
  for(let i=0;i<=n;i++)el(g,'text',{x:W-R+7,y:H-B-h(k*i)+4},num(k*i,rd));
  if(hd){el(g,'text',{x:0,y:11},o.level?(sf?'Height above bottom (in)':'From surface (in)'):'');el(g,'text',{x:W,y:11,'text-anchor':'end'},'Precipitation (in per day)')}
  for(let d=x0/24;d<x1/24;d++){const p=wr[d];if(!(p>=.005))continue;const a=X(d*24),w=X(d*24+24)-a,q=Math.min(2,w*.2),b=w-q,e=h(p),c=Math.min(3,e,b/2);
   el(g,'path',{d:`M${a+q/2} ${H-B}v${-(e-c)}q0 ${-c} ${c} ${-c}h${b-2*c}q${c} 0 ${c} ${c}v${e-c}z`,fill:'var(--s3)','fill-opacity':d<now?.55:.28})}}
 if(o.valve){let a=null;const at=i=>s.t[i]>=x0&&s.valve[i]==1;for(let i=0;i<=s.t.length;i++){if(i<s.t.length&&at(i)){if(a==null)a=i}else if(a!=null){el(g,'rect',{x:X(s.t[a]),y:hd+3,width:Math.max(3,X(Math.min(s.t[i-1]+1,x1))-X(s.t[a])),height:7,rx:2,fill:'var(--s2)'});a=null}}}
 const nd=(x1-x0)/24,st=Math.max(1,Math.ceil(nd/((W-L-R)/62)));
 for(let d=x0/24;d*24<x1;d++)if((x1/24-1-d)%st==0&&X(d*24+12)<W-14)el(g,'text',{x:X(d*24+12),y:H-6,'text-anchor':'middle'},day(d*24,{month:'short',day:'numeric'}));
 for(const l of [...lines].sort((a,b)=>!!b.ref-!!a.ref)){let p='',prev=null,e=null;
  for(let i=0;i<s.t.length;i++){if(s.t[i]<x0||l.v[i]==null)continue;p+=(prev!=null&&s.t[i]-prev<=6?'L':'M')+X(s.t[i]).toFixed(1)+' '+Y(l.v[i]).toFixed(1);prev=s.t[i];e=i}
  if(l===lines[0]&&o.level&&p){const a=p.split('M').filter(Boolean).map(q=>{const z=q.split('L'),b=H-B;return `M${z[0].split(' ')[0]} ${b}L${z.join('L')}L${z[z.length-1].split(' ')[0]} ${b}z`}).join('');el(g,'path',{d:a,fill:l.color,'fill-opacity':.13})}
  el(g,'path',{d:p||'M0 0',fill:'none',stroke:l.ref?'var(--ink2)':l.color,'stroke-width':l.ref?1.5:2.5,'stroke-linejoin':'round','stroke-linecap':l.ref?'butt':'round',...(l.ref?{'stroke-dasharray':'6 4'}:{})});
  if(e!=null&&!l.ref&&!o.mini){el(g,'circle',{cx:X(s.t[e]),cy:Y(l.v[e]),r:4,fill:l.color,stroke:'var(--surface)','stroke-width':2});
   if(lines.filter(q=>!q.ref).length==1)el(g,'text',{x:X(s.t[e])+4,y:Y(l.v[e])+(Y(l.v[e])-T<24||o.level&&l.v[e]<sf&&Y(l.v[e])-Y(sf)<24?19:-10),'text-anchor':'end',style:'fill:var(--ink);font-weight:600;paint-order:stroke;stroke:var(--surface);stroke-width:4px;stroke-linejoin:round'},num(l.v[e],o.dp??1))}}
 const cur=el(g,'line',{y1:T,y2:H-B,stroke:'var(--axis)',visibility:'hidden'}),dots=lines.map(l=>el(g,'circle',{r:4,fill:l.ref?'var(--ink2)':l.color,stroke:'var(--surface)','stroke-width':2,visibility:'hidden'}));
 g.addEventListener('pointermove',ev=>{const r=g.getBoundingClientRect(),t=x0+((ev.clientX-r.left)*W/r.width-L)/(W-L-R)*(x1-x0);let b=-1,bd=1e9;
  s.t.forEach((q,i)=>{if(q>=x0&&lines.some(l=>l.v[i]!=null)&&Math.abs(q-t)<bd){bd=Math.abs(q-t);b=i}});if(b<0)return;
  cur.setAttribute('x1',X(s.t[b]));cur.setAttribute('x2',X(s.t[b]));cur.setAttribute('visibility','visible');
  lines.forEach((l,k)=>{const v=l.v[b];dots[k].setAttribute('visibility',v==null?'hidden':'visible');if(v!=null){dots[k].setAttribute('cx',X(s.t[b]));dots[k].setAttribute('cy',Y(v))}});
  tip(ev,`<span class="sub">${day(s.t[b],{weekday:'short',month:'short',day:'numeric',hour:'numeric'})}</span>`+lines.map(l=>`<br>${esc(l.name)}: <b>${num(l.v[b],o.dp??1)}</b>`).join('')+(o.level&&sf&&lines[0].v[b]!=null?`<br>Water depth from surface: <b>${num(lines[0].v[b]-sf)}</b>`:'')+(o.level&&s.valve&&s.valve[b]!=null?`<br>Valve: <b>${s.valve[b]?'Open':'Closed'}</b>`:'')+(wr&&wr[Math.floor(s.t[b]/24)]!=null?`<br>Precipitation, ${Math.floor(s.t[b]/24)<now?'whole day':'whole day, partly projected'}: <b>${num(wr[Math.floor(s.t[b]/24)],2)} in</b>`:''))});
 g.addEventListener('pointerleave',()=>{$('tip').style.display='none';cur.setAttribute('visibility','hidden');dots.forEach(d=>d.setAttribute('visibility','hidden'))});
}
function rain(box,s,o,word='Projected'){const W=Math.max(box.clientWidth,200),H=230,L=46,R=12,T=20,B=40,yt=ticks(0,Math.max(...o.map(q=>q.p),.4),4),y1=yt[yt.length-1],Y=v=>T+(y1-v)/y1*(H-T-B),bw=(W-L-R)/o.length,w=Math.min(24,bw-4);
 const g=svg(box,W,H,`${s.name}: ${word.toLowerCase()} precipitation by day`),small=bw<44,every=small?Math.ceil(38/bw):1;
 for(const v of yt){el(g,'line',{x1:L,x2:W-R,y1:Y(v),y2:Y(v),stroke:v?'var(--grid)':'var(--axis)'});el(g,'text',{x:L-8,y:Y(v)+4,'text-anchor':'end'},num(v,yt[1]<.1?2:1))}
 o.forEach((q,i)=>{const c=L+bw*(i+.5),h=Y(0)-Y(q.p),r=Math.min(4,h);
  if(q.p>=.005){el(g,'path',{d:`M${c-w/2} ${Y(0)}v${-(h-r)}q0 ${-r} ${r} ${-r}h${w-2*r}q${r} 0 ${r} ${r}v${h-r}z`,fill:'var(--s3)','fill-opacity':i<7||word!='Projected'?1:.5});
   el(g,'text',{x:c,y:Y(q.p)-6,'text-anchor':'middle',style:'fill:var(--ink)'+(small?';font-size:10px':'')},num(q.p,2).replace(small?/^0/:/$^/,''))}
  if(i%every==0){el(g,'text',{x:c,y:H-22,'text-anchor':'middle'},iso(q.d,{weekday:'short'}));el(g,'text',{x:c,y:H-7,'text-anchor':'middle'},small?iso(q.d,{month:'numeric',day:'numeric'}):iso(q.d,{month:'short',day:'numeric'}))}
  const hit=el(g,'rect',{x:c-bw/2,y:0,width:bw,height:H,fill:'transparent'});
  hit.addEventListener('pointermove',ev=>tip(ev,`<span class="sub">${iso(q.d,{weekday:'long',month:'short',day:'numeric'})}</span><br>${word}: <b>${num(q.p,2)} in</b>${q.c==null?'':`<br>Chance: <b>${q.c}%</b>`}`));hit.addEventListener('pointerleave',()=>$('tip').style.display='none')})}
// Height above the bottom of the control structure. Sites without a known depth stay relative to the surface.
const high=(s,v)=>s.depth==null||v==null?null:v+s.depth,ref=(s,v)=>s.depth==null?v:high(s,v);
const COL=['var(--s1)','var(--s2)','var(--s3)','var(--s4)'];
const levelLines=(s,all)=>[...(all?s.levels:s.levels.slice(0,1)).map((c,i)=>({name:s.levels.length>1?c:s.depth==null?'Water depth from surface':'Water height in structure',v:s.series[c].v.map(v=>ref(s,v)),color:COL[i]})),...(s.set?[{name:'Set point',v:s.series[s.set].v.map(v=>ref(s,v)),ref:true}]:[])];
// The sites drawn as a cutaway of the ground: each control structure with its water at the true depth.
let clock=null,timer=null; // clock: the hour being replayed, or null for the latest reading
const where=v=>v==null?'':Math.abs(v)<.05?'at the field surface':`${num(Math.abs(v))} in ${v<0?'below':'above'} the field surface`;
function at(s,h){if(h==null||!s.t||!s.levels.length)return s.now;const g=c=>{const v=s.series[c].v;for(let i=s.t.length-1;i>=0;i--)if(s.t[i]<=h&&v[i]!=null)return h-s.t[i]<=6?v[i]:null;return null};
 let i=s.t.length-1;while(i>0&&s.t[i]>h)i--;return{level:g(s.levels[0]),set:s.set?g(s.set):null,valve:s.valve?s.valve[i]:null}}
function lines2(t,n){const o=[''];for(const p of t.split(/(?<=[\s_-])/)){if((o[o.length-1]+p).trimEnd().length>n&&o[o.length-1])o.push('');o[o.length-1]+=p}return o.map(x=>x.trim()).slice(0,3)}
function ground(box,list,one){const old=box.scrollLeft;box.innerHTML='';
 const W=Math.max(box.clientWidth,one?320:1180),slim=one&&W<620,H=one?(slim?760:620):640,G=one?160:206,left=one?0:Math.max(64,(W-1320)/2+40),right=one?0:Math.max(12,(W-1320)/2),cw=(W-left-right)/list.length,
  low=Math.max(...list.map(s=>Math.max(s.depth||0,...[s.now.level,s.now.set].map(v=>-(v||0)),...(s.t?s.levels.slice(0,1).flatMap(c=>s.series[c].v.map(v=>-(v||0))):[])))),
  deep=one&&one.depth?low+4:Math.max(48,Math.ceil((low+9)/12)*12),k=(H-G-(one?34:12))/deep,Y=v=>G-v*k,pw=one?Math.min(168,W*.27):Math.min(58,cw*.56);
 const g=svg(box,W,H,one?`Side view of the control structure at ${one.name}`:'Cutaway of the ground with the water in each control structure');g.style.width=W+'px';
 g.innerHTML=`<defs><linearGradient id="wg" x2="0" y2="1"><stop stop-color="var(--w1)"/><stop offset="1" stop-color="var(--w2)"/></linearGradient><linearGradient id="sg"><stop stop-color="var(--w2)" stop-opacity="0"/><stop offset="1" stop-color="var(--w1)" stop-opacity=".55"/></linearGradient><linearGradient id="pg" x2="0" y2="1"><stop stop-color="#a59d78"/><stop offset=".3" stop-color="#cbc39c"/><stop offset="1" stop-color="#57513a"/></linearGradient><linearGradient id="mg"><stop stop-color="#8e979c"/><stop offset=".4" stop-color="#e4e9eb"/><stop offset="1" stop-color="#7b8489"/></linearGradient><pattern id="rib" width="11" height="60" patternUnits="userSpaceOnUse"><path d="M1.5 0v60" stroke="#2c2819" stroke-width="2" stroke-opacity=".55"/><path d="M5 0v60" stroke="#fff" stroke-width="2" stroke-opacity=".22"/></pattern></defs>`;
 const wave=(y,a,n,ph)=>{let d=`M0 ${y}`;for(let i=0;i<n;i++){const x=W/n;d+=`q${x/2} ${(i+ph)%2?a:-a} ${x} 0`}return d+`V${H}H0z`};
 el(g,'path',{d:wave(G-26,34,3,0),fill:'var(--hill1)'});el(g,'path',{d:wave(G-8,26,4,1),fill:'var(--hill2)'});
 el(g,'rect',{x:0,y:G,width:W,height:H-G,fill:'var(--dirt1)'});
 [['--dirt2',11],['--dirt3',24],['--dirt4',deep*.78]].forEach(([c,d],i)=>el(g,'path',{d:wave(Y(-d),7+i*3,5+i,i),fill:`var(${c})`}));
 let st='';for(let i=0;i<W/26;i++){const x=(i*197)%W,y=G+26+(i*i*53+i*31)%(H-G-40);st+=`M${x} ${y}q${5+i%5} ${-4-i%4} ${10+i%7} 1q-3 ${5+i%3} ${-10-i%7} -1z`}el(g,'path',{d:st,fill:'#fff','fill-opacity':.09});
 // Grass: tapered blades in three layers, tall and dark at the back, short and light in front, over a ragged edge of turf.
 const rnd=n=>{const v=Math.sin(n*127.1+W)*43758.5453;return v-Math.floor(v)},blade=(x,y,h,b,w)=>`M${(x-w).toFixed(1)} ${y}Q${(x-w*.6+b*.2).toFixed(1)} ${(y-h*.6).toFixed(1)} ${(x+b).toFixed(1)} ${(y-h).toFixed(1)}Q${(x+w*.8+b*.35).toFixed(1)} ${(y-h*.5).toFixed(1)} ${(x+w).toFixed(1)} ${y}z`;
 const turf=(X0,X1,yo)=>[[13,17,'--g1',5.5,2.1],[8,13,'--g2',4.6,1.9],[4,9,'--g3',5.2,1.6]].forEach(([h0,h1,c,gap,w],q)=>{let d='';for(let x=X0,i=q*999;x<X1;x+=gap*(.55+rnd(i++)*.9)){const tuft=.65+.35*Math.sin(x/23+q*2)+.25*Math.sin(x/61);d+=blade(x,yo(x)+3+q*1.5,(h0+rnd(i+5e3)*h1)*Math.max(.45,tuft),(rnd(i+9e3)-.42)*(9-q*2),w)}el(g,'path',{d,fill:`var(${c})`})});
 const grass=()=>{let d=`M0 ${G-1}H${W}V${G+5}`;for(let x=W,i=0;x>0;i++){const a=7+rnd(i+77)*13;x-=a;d+=`q${-a*.5} ${3+rnd(i+300)*9} ${-a} 0`}el(g,'path',{d:d+'z',fill:'var(--g1)'});turf(-4,W+4,()=>G)};
 // Solar panel standing on the lid at (cx, y), z times its normal size
 const solar=(q,cx,y,z)=>{const a=x=>(cx+x*z).toFixed(1),b=v=>(y-v*z).toFixed(1);el(q,'path',{d:`M${a(-3)} ${b(0)}V${b(22)}H${a(3)}V${b(0)}z`,fill:'url(#mg)'});
  el(q,'path',{d:`M${a(-40)} ${b(12)}L${a(-31)} ${b(46)}H${a(31)}L${a(40)} ${b(12)}z`,fill:'#17386b',stroke:'#dfe5e8','stroke-width':Math.max(1.5,2.6*z),'stroke-linejoin':'round'});
  el(q,'path',{d:[-.5,0,.5].map(t=>`M${a(80*t)} ${b(12)}L${a(62*t)} ${b(46)}`).join('')+`M${a(-37)} ${b(23)}H${a(37)}M${a(-34)} ${b(34.5)}H${a(34)}`,stroke:'#8fb4e8','stroke-width':1,fill:'none'});
  el(q,'path',{d:`M${a(-31)} ${b(46)}H${a(-12)}L${a(-24)} ${b(12)}H${a(-40)}z`,fill:'#fff','fill-opacity':.16})};
 // The bottom is at the depth entered for the site; until then it is only a placeholder.
 const base=s=>Y(-(s.depth||deep-4)),gh=Math.min(8*k,58);
 return one?side(g,one):front();
 // Front view, as the water meets it: rails, riser boards, and the gate at the bottom on the actuator's rod.
 function front(){grass();
 for(let d=deep>72?24:12;d<deep;d+=deep>72?24:12){el(g,'line',{x1:left-6,x2:W-right,y1:Y(-d),y2:Y(-d),stroke:'#fff','stroke-opacity':.13});el(g,'text',{x:left-14,y:Y(-d)+4,'text-anchor':'end',class:'w'},d+' in')}
 el(g,'text',{x:left-14,y:G+25,'text-anchor':'end',class:'w'},'Field');
 (list.every(s=>s.depth!=null)?['Water','height','(in)']:list.every(s=>s.depth==null)?['From','surface','(in)']:[]).forEach((t,i)=>el(g,'text',{x:left-14,y:22+i*16,'text-anchor':'end'},t));
 const parts=list.map((s,i)=>{const cx=left+cw*(i+.5),x=cx-pw/2,top=Y(8),bot=base(s),gw=pw*.62,q=el(g,'g',{class:'site',tabindex:0,role:'button','aria-label':`${s.name}: water ${where(s.now.level)}, valve ${s.now.valve==null?'unknown':s.now.valve?'open':'closed'}`});
  el(q,'rect',{class:'hit',x:cx-cw/2+3,y:2,width:cw-6,height:H-4,rx:14});
  el(q,'rect',{x:x-6,y:top,width:pw+12,height:bot-top+5,rx:2,fill:'url(#mg)'});el(q,'rect',{x,y:top,width:pw,height:bot-top,fill:'var(--bore)'});
  const bh=11*k;for(let y=bot-gh-4;y>Y(3);y-=bh){const h=Math.min(bh-2,y-Y(4));if(h<8)break;el(q,'rect',{x:x+2,y:y-h,width:pw-4,height:h,fill:'#565e62'});for(const a of [.2,.8])el(q,'circle',{cx:x+pw*a,cy:y-h/2,r:2,fill:'#c9d0d3'})}
  el(q,'rect',{x:x+2,y:bot-gh-2,width:pw-4,height:gh+2,fill:'#474e52'});el(q,'path',{d:`M${cx-gw/2} ${bot}v${-gh+10}q0 -8 8 -8h${gw-16}q8 0 8 8v${gh-10}z`,fill:'#0b0f12'});
  const w=el(q,'rect',{x,width:pw,fill:'url(#wg)','fill-opacity':.8}),f=el(q,'rect',{x,width:pw,height:3,fill:'#d6ecff'});
  const run=el(q,'path',{d:[.3,.5,.7].map(a=>`M${cx-gw/2+gw*a} ${bot-gh+8}V${bot-3}`).join(''),class:'flow'});
  const rod=el(q,'line',{x1:cx,x2:cx,y1:top+30,stroke:'#eef2f3','stroke-width':3}),gate=el(q,'rect',{x:cx-gw/2-3,width:gw+6,height:gh-2,rx:3,stroke:'#1d1512','stroke-width':1.5});
  el(q,'rect',{x:cx-5,y:top+5,width:10,height:28,rx:3,fill:'url(#mg)',stroke:'#1d1512'});solar(q,cx,top-5,pw/92);el(q,'rect',{x:x-9,y:top-5,width:pw+18,height:9,rx:3,fill:'#22272a',stroke:'#5b656b'});
  const m=el(q,'line',{x1:x-11,x2:x+pw+11,stroke:'#fff','stroke-width':2.5,'stroke-dasharray':'5 3'});
  const ns=lines2(s.name,Math.floor(cw/7.1));ns.forEach((t,j)=>el(q,'text',{x:cx,y:22+j*16,'text-anchor':'middle',style:'font-weight:600'},t));
  const v=el(q,'text',{x:cx,y:22+ns.length*16+13,'text-anchor':'middle',class:'n'}),o=el(q,'text',{x:cx,y:22+ns.length*16+31,'text-anchor':'middle',style:'font-weight:600'});
  q.onclick=()=>pick(s.id);q.onkeydown=e=>{if(e.key=='Enter'||e.key==' '){e.preventDefault();pick(s.id)}};
  return h=>{const n=at(s,h),y=n.level==null?bot:Math.max(top+4,Math.min(bot,Y(n.level))),gy=bot-gh+1-(n.valve?gh*.86:0);w.setAttribute('y',y);w.setAttribute('height',Math.max(0,bot-y));f.setAttribute('y',y);f.setAttribute('visibility',n.level==null?'hidden':'visible');
   m.setAttribute('visibility',n.set==null?'hidden':'visible');if(n.set!=null){m.setAttribute('y1',Y(n.set));m.setAttribute('y2',Y(n.set))}
   gate.setAttribute('y',gy);gate.setAttribute('fill',n.valve?'var(--s2)':'#aab3b7');rod.setAttribute('y2',gy);run.setAttribute('visibility',n.valve?'visible':'hidden');v.textContent=num(ref(s,n.level));o.textContent=n.valve?'Valve open':'';const fy=Math.max(y+4,bot-gh+8);run.setAttribute('d',[.3,.5,.7].map(a=>`M${cx-gw/2+gw*a} ${Math.min(fy,bot-4)}V${bot-3}`).join(''))}});
 box.scrollLeft=old;return h=>parts.forEach(p=>p(h))}
 // Side view: field pipe, boards with the gate below them, outlet pipe and ditch.
 function side(g,s){const cx=W*(slim?.735:.72),x=cx-pw/2,xr=cx+pw/2,top=Y(8),bot=base(s),pt=bot-gh,room=W-xr,b0=xr+room*.2,b1=xr+room*.52,yb=H-4,bx=y=>b0+(b1-b0)*(y-G)/(yb-G),bw=slim?7:11,end=bx(bot)+14,pond=bot+8;
 const sat=el(g,'rect',{x:0,width:x,fill:'url(#sg)'});grass();
 el(g,'path',{d:`M${b0} ${G}L${b1} ${yb}H${W}V${G}z`,fill:'var(--hill2)'});el(g,'path',{d:`M${b0} ${G+1}L${b1} ${yb}`,stroke:'var(--g1)','stroke-width':8,'stroke-linecap':'round'});
 el(g,'path',{d:`M${bx(pond)} ${pond}H${W}V${H}H${b1}z`,fill:'url(#wg)'});el(g,'rect',{x:0,y:yb,width:W,height:H-yb,fill:'var(--dirt4)'});
 {let d=['',''];for(let y=G+10,i=0;y<pond;y+=2.6,i++)d[i%2]+=blade(bx(y)+1,y,8+rnd(i+40)*9,7+rnd(i+90)*8,2);d.forEach((d,i)=>el(g,'path',{d:d||'M0 0',fill:`var(--g${i+2})`}))}
 const spill=el(g,'path',{d:`M${end-3} ${bot-gh*.42}q22 2 26 ${pond-bot+gh*.42+2}h-15q-2 ${-gh*.25} -11 ${-gh*.2}z`,fill:'var(--w1)'});
 const tube=(a,b)=>{el(g,'rect',{x:a,y:pt,width:b-a,height:gh,rx:3,fill:'url(#pg)'});el(g,'rect',{x:a,y:pt,width:b-a,height:gh,rx:3,fill:'url(#rib)'})};tube(-6,x);tube(xr,end);el(g,'ellipse',{cx:end,cy:bot-gh/2,rx:5,ry:gh/2,fill:'#2c2819'});
 // structure
 el(g,'rect',{x:x-6,y:top,width:pw+12,height:bot-top+7,rx:2,fill:'url(#mg)'});el(g,'rect',{x,y:top,width:pw,height:bot-top,fill:'var(--bore)'});
 const w=el(g,'rect',{x,width:pw/2,fill:'url(#wg)'}),f=el(g,'rect',{x,width:pw/2-bw/2,height:3,fill:'#d6ecff'}),lo=el(g,'rect',{x:cx,width:pw/2,fill:'url(#wg)'});
 el(g,'rect',{x:x-7,y:pt+2,width:8,height:gh-4,fill:'var(--w2)'});const out=el(g,'rect',{x:xr-1,width:8,fill:'var(--w2)'});
 el(g,'rect',{x:cx-bw/2,y:pt,width:bw,height:gh,fill:'#0b0f12'});const run=el(g,'rect',{x:cx-bw/2-1,y:pt+3,width:bw+2,height:gh-3,fill:'var(--w1)'}),fl=el(g,'path',{d:[.35,.6,.85].map(a=>`M${cx-pw*.3} ${pt+gh*a}H${cx+pw*.44}`).join(''),class:'flow'});
 for(let y=pt-2,bh=8*k;y>Y(5);y-=bh){const h=Math.min(bh-2,y-Y(6));if(h<6)break;el(g,'rect',{x:cx-bw/2,y:y-h,width:bw,height:h,fill:'#5d666a',stroke:'#c9d0d3','stroke-width':1})}
 const rx=cx-bw/2-6,rod=el(g,'line',{x1:rx,x2:rx,y1:top+44,stroke:'#eef2f3','stroke-width':3}),gate=el(g,'rect',{x:rx-3,width:8,height:gh-1,rx:2,stroke:'#1d1512','stroke-width':1.5});
 el(g,'rect',{x:rx-6,y:top+8,width:12,height:40,rx:3,fill:'url(#mg)',stroke:'#1d1512'});solar(g,cx,top-8,slim?.95:1.3);el(g,'rect',{x:x-13,y:top-8,width:pw+26,height:13,rx:3,fill:'#22272a',stroke:'#5b656b'});
 for(let d=deep>72?24:12;d<deep-4;d+=deep>72?24:12)if(Y(-d)<pt-4){el(g,'line',{x1:x-18,x2:x-7,y1:Y(-d),y2:Y(-d),stroke:'#fff','stroke-opacity':.8});el(g,'text',{x:x-23,y:Y(-d)+4,'text-anchor':'end',class:'w'},d+' in')}
 const m=el(g,'line',{x1:x-14,x2:cx-bw/2-2,stroke:'#fff','stroke-width':2.5,'stroke-dasharray':'5 3'}),o=el(g,'text',{x:cx,y:top-(slim?62:78),'text-anchor':'middle',style:'font-weight:600;font-size:15px'}),v=el(g,'text',{x:x+6,class:'n w',style:slim?'font-size:15px':'font-size:20px'});
 if(!slim){const T=(a,y,t,c,an)=>el(g,'text',{x:a,y,'text-anchor':an||'middle',style:'font-weight:600',class:c},t);el(g,'rect',{x:x-178,y:bot-gh/2-12,width:114,height:24,rx:12,fill:'#2b1a13'});T(x-121,bot-gh/2+5,'From the field','w');T(W-14,pond+16>H-6?H-8:pond+16,'Ditch','w','end');
  T(xr-pw*.22,Y(-3),'Boards','w');}
 return h=>{const n=at(s,h),y=n.level==null?bot:Math.max(top+6,Math.min(bot,Y(n.level))),a=n.valve==1,gy=pt+1-(a?gh*.9:0),ly=Math.max(a?y:0,bot-gh*(a?.72:.16)),fh=Math.min(gh-3,bot-y);run.setAttribute('y',bot-fh);run.setAttribute('height',fh);fl.setAttribute('d',[.25,.5,.75].map(q=>`M${cx-pw*.3} ${bot-(bot-ly)*q}H${cx+pw*.44}`).join(''));
  w.setAttribute('y',y);w.setAttribute('height',bot-y);sat.setAttribute('y',Math.max(G+3,y));sat.setAttribute('height',n.level==null?0:H-Math.max(G+3,y));f.setAttribute('y',y);f.setAttribute('visibility',n.level==null?'hidden':'visible');
  lo.setAttribute('y',ly);lo.setAttribute('height',bot-ly);out.setAttribute('y',ly);out.setAttribute('height',bot-ly-2);for(const e of [run,fl,spill])e.setAttribute('visibility',a?'visible':'hidden');
  m.setAttribute('visibility',n.set==null?'hidden':'visible');if(n.set!=null){m.setAttribute('y1',Y(n.set));m.setAttribute('y2',Y(n.set))}
  gate.setAttribute('y',gy);gate.setAttribute('fill',a?'var(--s2)':'#c3cbce');rod.setAttribute('y2',gy);v.textContent=num(ref(s,n.level))+(n.level==null||slim||ref(s,n.level)>=99.95?'':' in');v.setAttribute('y',y-9<top+30?y+28:y-9);o.textContent=n.valve==null?'':a?'Valve open':'Valve closed'}}}
const PLAY='<svg viewBox="0 0 20 20"><path d="M5 2.5v15l13-7.5z"/></svg>',PAUSE='<svg viewBox="0 0 20 20"><path d="M4 3h4.5v14H4zM11.5 3H16v14h-4.5z"/></svg>';
function replay(box,list,move){if(!last){move(null);box.remove();return}const x0=Math.max(span()[0],first),d0=Math.floor(x0/24),avg=d=>{const a=list.map(s=>(P[s.id]||{})[d]).filter(v=>v!=null);return a.length?a.reduce((p,q)=>p+q,0)/a.length:null};
 const D1=[];for(let d=d0;d<=Math.floor(last/24);d++)D1.push([d,avg(d)]);const mx=Math.max(.5,...D1.map(q=>q[1]||0)),pc=h=>Math.max(0,Math.min(100,(h-x0)/Math.max(1,last-x0)*100));
 box.innerHTML=`<div class="in"><button class="play" aria-label="Replay the water levels">${PLAY}</button><div class="when"><b></b><span class="sub"></span></div><div class="track">${D1.map(([d,p])=>p>=.005?`<i style="left:calc(${pc(d*24)}% + 1px);width:calc(${pc(d*24+24)-pc(d*24)}% - 2px);height:${Math.max(2,p/mx*26)}px"></i>`:'').join('')}<input type="range" id="clock" min="${x0}" max="${last}" step="1" aria-label="Time shown in the picture"></div></div>`;
 const b=box.querySelector('.play'),r=box.querySelector('input'),t=box.querySelector('b'),u=box.querySelector('.when .sub');if(clock!=null&&(clock<x0||clock>=last))clock=null;
 const show=()=>{const h=clock??last,p=avg(Math.floor(h/24));r.value=h;t.textContent=clock==null?'Latest readings':day(h,{weekday:'short',month:'short',day:'numeric',hour:'numeric'});r.setAttribute('aria-valuetext',t.textContent);
   u.textContent=p==null?'Drag to replay the water levels':`Precipitation ${day(h,{month:'short',day:'numeric'})}: ${num(p,2)} in${list.length>1?', average of the sites':''}`;move(clock)},stop=()=>{clearInterval(timer);timer=null;b.innerHTML=PLAY;b.setAttribute('aria-label','Replay the water levels')};
 r.oninput=()=>{stop();clock=+r.value>=last?null:+r.value;show()};
 b.onclick=()=>{if(timer)return stop();if(clock==null)clock=x0;b.innerHTML=PAUSE;b.setAttribute('aria-label','Pause');const inc=Math.max(1,Math.round((last-x0)/260));timer=setInterval(()=>{clock+=inc;if(clock>=last){clock=null;stop()}show()},45);show()};show()}
function card(parent,title,sub,cls){const c=document.createElement('section');c.className=cls;c.innerHTML=`<h3>${esc(title)}</h3>${sub||''}`;parent.append(c);return c}
const rainKey=on=>on?'<span><i class="r"></i>Daily precipitation (right axis)</span>':'';
const rainNote='Precipitation is Open-Meteo\'s estimate for the site\'s location, not a rain gauge reading. Snow is counted as melted water.';
const credit=()=>F?`Forecast by <a href="https://open-meteo.com/">Open-Meteo</a>, ${stamp(F.made)}. Snow is counted as melted water.`:'';
function overview(v){const lv=D.sites.filter(s=>s.t&&s.levels.length),r7=D.sites.map(s=>outlook(s,7)),rg=range(r7.find(Boolean));
 const cell=(l,x)=>`<td data-l="${l}">${x}</td>`;
 v.innerHTML=`<section class="hero"><h1 class="vh">All drainage sites</h1><div class="ground"></div><div class="time"></div></section>
 <section class="band"><div class="in"><h2>All sites</h2><p class="sub p">Water depth and set point are inches from the field surface: negative is below it, positive is above it. Water height is inches above the bottom of the control structure. Times are Eastern.${D.sites.some(s=>s.depth==null)?' A dash means the depth of that structure has not been entered yet, so its bottom in the picture is a placeholder.':''}</p><table class="sites"><thead><tr><th>Site</th><th>County</th><th>Water depth from<br>surface (in)</th><th>Water height in<br>control structure (in)</th><th>Set point, from<br>surface (in)</th><th>Valve status</th><th>Projected precipitation,<br>next 7 days (in)</th><th>Last reading</th></tr></thead><tbody>${D.sites.map((s,i)=>`<tr><td><button class="lk" data-s="${s.id}">${esc(s.name)}</button></td>${cell('County',esc(s.county||'–'))}${cell('Water depth from surface (in)',`<b>${num(s.now.level)}</b>`)}${cell('Water height in structure (in)',num(high(s,s.now.level)))}${cell('Set point, from surface (in)',num(s.now.set))}${cell('Valve status',valve(s.now.valve))}${cell('Projected, next 7 days (in)',num(total(r7[i]),2))}${cell('Last reading',stamp(s.now.ts))}</tr>`).join('')}</tbody></table><p class="sub foot">${rg?`Precipitation covers ${rg}. `:''}${credit()}</p></div></section>`;
 replay(v.querySelector('.time'),D.sites,ground(v.querySelector('.ground'),D.sites));
 v.querySelectorAll('[data-s]').forEach(b=>b.onclick=()=>pick(b.dataset.s));
 if(!lv.length)return;const wetAll=lv.flatMap(wet),tall=lv.filter(s=>s.depth!=null);const h=document.createElement('section');h.className='band water';h.innerHTML=`<div class="in"><h2>Water ${tall.length?'height':'depth'}, site by site</h2><p class="sub p">${tall.length?'Water height is inches above the bottom of the control structure (0), and the stronger line is the field surface.':'Water depth is inches from the field surface, the stronger line at 0.'} ${tall.length&&tall.length<lv.length?'Sites marked "from surface" still need the depth of their structure.':''}${tall.length?' Each graph has its own scale, because the structures differ in depth.':' All graphs share one scale, so they can be compared.'}${wetAll.length?' '+rainNote:''}</p><div class="lg"><span><i style="border-color:var(--s1)"></i>Water</span><span><i class="d"></i>Set point</span>${lv.some(s=>s.valve)?'<span><i class="b"></i>Valve open</span>':''}${rainKey(wetAll.length)}</div><div class="grid"></div></div>`;v.append(h);
 const [x0,x1]=span(),fit=a=>extent([...a.flatMap(s=>[...levelLines(s).map(l=>[s.t,l.v]),[[x1],[s.depth||0]]]),[[x1],[0]]],x0,x1),yS=fit(lv.filter(s=>s.depth==null)),G=h.querySelector('.grid');
 for(const s of lv){const c=document.createElement('section');c.className='mini';c.innerHTML=`<div class="hd"><button class="lk"><h3>${esc(s.name)}</h3></button><span class="big">${num(ref(s,s.now.level))}${tall.length&&s.depth==null?' <span class="sub foot">from surface</span>':''}</span></div>`;c.querySelector('button').onclick=()=>pick(s.id);G.append(c);const y=s.depth==null?yS:fit([s]);if(y)chart(plot(c),s,levelLines(s),{h:172,y,mini:true,level:true,valve:!!s.valve,rain:wetAll.length?Math.max(...wetAll):null})}}
function plot(c){const d=document.createElement('div');d.style.marginTop='8px';c.append(d);return d}
// Farmer contacts. What is typed on the page is kept in this browser and wins over the contacts saved in the file.
const KEY='drainage-contacts',mailOk=e=>/^[^\s@,;<>?&]+@[^\s@,;<>?&]+\.[^\s@,;<>?&]+$/.test(e||''),sample=e=>/@example\.(com|org|net)$/i.test(e||'');
let kept={};try{kept=JSON.parse(localStorage.getItem(KEY))||{}}catch(e){}
const farmer=s=>(kept.farmers||{})[s.id]||s.farmer||{name:'',email:''},me=()=>kept.me||D.me||{name:'',email:''};
const drafts={};let panel=null; // panel: 'mail' or 'edit' while open; drafts and typed contacts survive a redraw
function letter(s){const n=s.now,f=farmer(s),o=outlook(s,7),t=total(o),side=v=>v==0?'at the field surface':`${num(Math.abs(v))} in ${v<0?'below':'above'} the field surface`,L=[];
 if(n.level!=null)L.push(`- Water: ${side(n.level)}`);if(high(s,n.level)!=null)L.push(`- Water height in the control structure: ${num(high(s,n.level))} in`);
 if(n.set!=null)L.push(`- Set point: ${side(n.set)}`);if(n.valve!=null)L.push(`- Drainage valve: ${n.valve?'open':'closed'}`);
 if(t!=null)L.push(`- Projected precipitation, ${range(o)}: ${num(t,2)} in`);
 return {subject:`Drainage update: ${s.name}`,body:`Hello${f.name?' '+f.name:''},\n\nHere is the latest from ${s.name}${n.ts?` (last reading ${stamp(n.ts)})`:''}:\n\n${L.join('\n')}\n\n${me().name?`Regards,\n${me().name}`:'Regards'}`,copy:true}}
function contact(v,s){const c=document.createElement('section');c.className='contact';v.append(c);
 const draw=()=>{const f=farmer(s),m=me(),ok=mailOk(f.email);
  c.innerHTML=`<div class="who"><div><p class="sub foot" style="margin:0">Farmer</p><b>${esc(f.name||'Not entered')}</b><br><span class="sub">${esc(f.email||'No email address')}</span></div><div class="acts"><button class="btn go" data-p="mail" aria-expanded="${panel=='mail'}">Email farmer</button><button class="btn" data-p="edit" aria-expanded="${panel=='edit'}">Edit contact</button></div></div>`;
  c.querySelectorAll('[data-p]').forEach(b=>b.onclick=()=>{panel=panel==b.dataset.p?null:b.dataset.p;draw();const i=c.querySelector('.form textarea,.form input');if(i)i.focus()});
  if(panel=='edit'){const q=drafts['e'+s.id]=drafts['e'+s.id]||{fn:f.name,fe:f.email,mn:m.name,me:m.email};
   c.insertAdjacentHTML('beforeend',`<form class="form" novalidate><div class="two"><label>Farmer's name<input name="fn"></label><label>Farmer's email<input name="fe" type="email"></label><label>Your name (signs the email)<input name="mn"></label><label>Your email (for your copy)<input name="me" type="email"></label></div><div class="acts"><button class="btn go">Save</button><button class="btn" type="button">Cancel</button><span class="sub foot" role="status" style="margin:0">Saved in this browser, on this computer only.</span></div></form>`);
   const F=c.querySelector('form'),I=F.elements;for(const k in q){I[k].value=q[k];I[k].oninput=()=>q[k]=I[k].value}
   F.querySelector('[type=button]').onclick=()=>{delete drafts['e'+s.id];panel=null;draw()};
   F.onsubmit=ev=>{ev.preventDefault();const g=k=>I[k].value.trim(),say=t=>F.querySelector('[role=status]').textContent=t;
    for(const k of ['fe','me'])if(g(k)&&!mailOk(g(k))){say('That email address does not look right.');I[k].focus();return}
    const next={farmers:{...kept.farmers,[s.id]:{name:g('fn'),email:g('fe')}},me:{name:g('mn'),email:g('me')}};
    try{localStorage.setItem(KEY,JSON.stringify(next))}catch(e){say('This browser would not save it. Add it to settings.json instead.');return}
    kept=next;delete drafts['e'+s.id];if(drafts[s.id]&&!drafts[s.id].mine)delete drafts[s.id];panel=null;draw()}}
  if(panel=='mail'){let q=drafts[s.id];if(!q||!q.mine)q=drafts[s.id]=letter(s);const cc=mailOk(m.email);
   c.insertAdjacentHTML('beforeend',`<form class="form"><label>Subject<input name="subject"></label><label>Message<textarea name="body" rows="12"></textarea></label>${cc?`<label class="ck"><input type="checkbox" name="copy">Send a copy to ${esc(m.email)}</label>`:''}<div class="acts"><a class="btn go">Open in my email app</a><button class="btn" type="button" data-a="copy">Copy message</button><button class="btn" type="button" data-a="reset">Start over</button></div><p class="sub foot" role="status" style="margin:0"></p></form>`);
   const F=c.querySelector('form'),I=F.elements,A=F.querySelector('a'),S=F.querySelector('[role=status]');F.onsubmit=ev=>ev.preventDefault();
   const base=()=>!ok?'Add the farmer\'s email under "Edit contact" first.':(sample(f.email)?'This is an example address, so nobody will receive it. ':'')+'Nothing is sent until you press Send in your email app.';
   const sync=()=>{const x=encodeURIComponent,at=e=>x(e).replace('%40','@'),u=`mailto:${at(f.email||'')}?${cc&&q.copy?`cc=${at(m.email)}&`:''}subject=${x(q.subject)}&body=${x(q.body.replace(/\r?\n/g,'\r\n'))}`,long=u.length>2000;
    if(ok&&!long){A.href=u;A.removeAttribute('aria-disabled')}else{A.removeAttribute('href');A.setAttribute('aria-disabled','true')}
    S.textContent=ok&&long?'This message is too long to hand over to some email apps. Use "Copy message" and paste it into a new email.':base()};
   for(const k of ['subject','body']){I[k].value=q[k];I[k].oninput=()=>{q[k]=I[k].value;q.mine=true;sync()}}
   if(I.copy){I.copy.checked=q.copy;I.copy.onchange=()=>{q.copy=I.copy.checked;q.mine=true;sync()}}
   F.querySelector('[data-a=reset]').onclick=()=>{delete drafts[s.id];draw()};
   F.querySelector('[data-a=copy]').onclick=async()=>{const t=`To: ${f.email}\n${cc&&q.copy?`Cc: ${m.email}\n`:''}Subject: ${q.subject}\n\n${q.body}`;try{await navigator.clipboard.writeText(t);S.textContent='Copied, with the address and subject at the top.'}catch(e){I.body.select();S.textContent='Press Ctrl+C (Cmd+C on a Mac) to copy the selected message.'}};
   sync()}};
 draw()}
// Readings of the site's ZENTRA Cloud data logger
let metric=false;const US={'°C':[v=>v*1.8+32,'°F'],'mm':[v=>v/25.4,'in'],'mm/h':[v=>v/25.4,'in/h'],'m/s':[v=>v*2.236936,'mph'],'km':[v=>v/1.609344,'mi']};
const cv=(u,v)=>v==null?null:!metric&&US[u]?US[u][0](v):v,cu=u=>!metric&&US[u]?US[u][1]:u,dg=u=>['mm','kPa'].includes(u)?2:['W/m²','%','mV'].includes(u)?0:u=='m³/m³'?3:1;
const compass=d=>['north','northeast','east','southeast','south','southwest','west','northwest'][Math.round(d/45)%8];
function sensors(v,s){const g=s.logger,M=n=>g.m.find(m=>m.n==n),end=g.t[g.t.length-1],x=[Math.floor(Math.max(days?end-days*24:g.t[0],g.t[0])/24)*24,(Math.floor(end/24)+1)*24];
 const vp=M('Vapor Pressure'),vd=M('VPD'),hum=(a,b)=>a==null||b==null||a+b<=0?null:a/(a+b)*100,wd=M('Wind Direction'),gu=M('Gust Speed'),pr=M('Precipitation'),bt=M('Battery Percent');
 const sum=pr?pr.v.reduce((a,q,i)=>g.t[i]>=x[0]?a+(q||0):a,0):null,when=`${day(x[0],{month:'short',day:'numeric'})} – ${day(end,{month:'short',day:'numeric'})}`;
 const tile=(l,b,u,t)=>`<div><dt>${l}</dt><dd class="big">${b} <small>${esc(u)}</small>${t?`<div class="sub">${t}</div>`:''}</dd></div>`,one=(n,l,t)=>{const m=M(n);return m?tile(l,num(cv(m.u,m.now),dg(m.u)),cu(m.u),t):''};
 // Soil sensors: the lowest and highest latest value.
  const span2=(n,l)=>{const a=g.m.filter(m=>m.n==n&&m.now!=null);if(!a.length)return '';const u=a[0].u,f=q=>num(cv(u,q),dg(u)==2?1:dg(u)==3?2:dg(u)),lo=f(Math.min(...a.map(m=>m.now))),hi=f(Math.max(...a.map(m=>m.now)));return tile(l,lo==hi?lo:`${lo} to ${hi}`,cu(u),a.length>1?`${a.length} readings, lowest to highest`:'')};
  v.innerHTML=`<div class="head"><div><h2>Sensors at this site</h2><p class="sub p">${esc(g.name)}, ZENTRA Cloud logger ${esc(g.sn)}. Last reading ${stamp(g.ts)}.</p></div><div class="seg" role="group" aria-label="Units"><button aria-pressed="${!metric}">US units</button><button aria-pressed="${metric}">Metric</button></div></div>
 ${g.notes.map(t=>`<p class="note">${icon('warning')}<span>${esc(t)}</span></p>`).join('')}
 <dl class="tiles">${one('Air Temperature','Air temperature')}${vp&&vd?tile('Relative humidity',num(hum(vp.now,vd.now),0),'%'):''}${one('Wind Speed','Wind',`${wd?`from the ${compass(wd.now)}`:''}${gu?`, gusts ${num(cv(gu.u,gu.now))}`:''}`)}${one('Solar Radiation','Solar radiation')}${pr?tile('Rain gauge',num(cv(pr.u,sum),2),cu(pr.u),when):''}${one('Atmospheric Pressure','Air pressure')}${span2('Water Content','Soil water content')}${span2('Matric Potential','Soil matric potential')}${span2('Soil Temperature','Soil temperature')}${span2('Saturation Extract EC','Soil salinity (EC)')}${bt?tile('Logger battery',num(bt.now,0),'%'):''}</dl><div class="grid two"></div>`;
 v.querySelectorAll('.seg button').forEach((b,i)=>b.onclick=()=>{metric=!!i;sensors(v,s)});
 const G=v.querySelector('.grid'),box=(t,sub)=>{const c=document.createElement('section');c.className='mini';c.innerHTML=`<h3>${esc(t)}</h3>${sub||''}`;G.append(c);return plot(c)},
  draw=(t,ls,zero,dp)=>{const q=extent([...ls.map(l=>[g.t,l.v]),...(zero?[[[end],[0]]]:[])],x[0],x[1]);if(!q)return;chart(box(t,ls.length>1?`<div class="lg">${ls.map(l=>`<span><i style="border-color:${l.color}"></i>${esc(l.name)}</span>`).join('')}</div>`:''),{name:s.name,t:g.t},ls,{h:240,y:q,x,dp})},
  line=(m,name,i)=>({name:name||m.n,v:m.v.map(q=>cv(m.u,q)),color:COL[i||0]}),used=new Set(['Vapor Pressure','VPD','Precipitation','Gust Speed','Wind Speed','Air Temperature','Solar Radiation','Atmospheric Pressure']);
 // Soil and water sensors first: anything that is not part of the weather station, one line for each port.
 // A probe with several depths gets its own graph; the other sensors share one, up to four lines each.
  const title=n=>({'Water Content':'Soil water content','Matric Potential':'Soil matric potential','Soil Temperature':'Soil temperature','Saturation Extract EC':'Soil salinity, saturation extract EC'})[n]||n;
  for(const n of ['Water Content','Matric Potential','Soil Temperature',...new Set(g.m.map(m=>m.n))].filter((n,i,a)=>a.indexOf(n)==i&&!used.has(n))){const a=g.m.filter(m=>m.n==n&&m.v),one=a.filter(m=>!m.d),sets=[];for(let i=0;i<one.length;i+=4)sets.push(one.slice(i,i+4));
   for(const p of new Set(a.filter(m=>m.d).map(m=>m.p))){const q=a.filter(m=>m.d&&m.p==p);for(let i=0;i<q.length;i+=4)sets.push(q.slice(i,i+4))}
   for(const q of sets)draw(`${title(n)}${q[0].d?` by depth, port ${q[0].p}`:''} (${cu(q[0].u)})`,q.map((m,k)=>line(m,m.d||(a.length>1?`Port ${m.p}, ${m.s}`:title(n)),k)),false,dg(q[0].u))}
 const T=M('Air Temperature'),W=M('Wind Speed'),R=M('Solar Radiation'),A=M('Atmospheric Pressure');
 if(T)draw(`Air temperature (${cu(T.u)})`,[line(T)]);if(vp&&vd)draw('Relative humidity (%)',[{name:'Relative humidity',v:vp.v.map((q,i)=>hum(q,vd.v[i])),color:COL[0]}],false,0);
 if(W)draw(`Wind (${cu(W.u)})`,[line(W,'Hourly average'),...(gu?[line(gu,'Strongest gust',1)]:[])],true);if(R)draw(`Solar radiation (${R.u})`,[line(R)],true,0);if(A)draw(`Air pressure (${A.u})`,[line(A)],false,2);
 if(pr&&sum>0){const by=new Map();g.t.forEach((t,i)=>{if(t>=x[0])by.set(Math.floor(t/24),(by.get(Math.floor(t/24))||0)+(pr.v[i]||0)/25.4)});rain(box('Rain gauge, by day (in)'),s,[...by].map(([d,p])=>({d:new Date(d*864e5).toISOString().slice(0,10),p})),'Measured')}
 v.insertAdjacentHTML('beforeend',`<details><summary>Show every measurement from this logger</summary><div class="scroll"><table><thead><tr><th>Measurement</th><th>Sensor</th><th>Port</th><th>Latest</th></tr></thead><tbody>${g.m.map(m=>`<tr><td>${esc(m.n)}</td><td>${esc(m.s)}</td><td>${esc(m.p)}${m.d?', '+esc(m.d):''}</td><td>${num(cv(m.u,m.now),dg(m.u))} ${esc(cu(m.u))}</td></tr>`).join('')}</tbody></table></div></details>${vp&&vd?'<p class="sub foot">Relative humidity is calculated from the vapor pressure and vapor pressure deficit.</p>':''}`)}
function detail(v,s){const n=s.now,o=outlook(s,14),fact=(a,b,u)=>`<div><dt>${a}</dt><dd class="big">${b}${u&&b!='–'?` <small>${u}</small>`:''}</dd></div>`;
 v.innerHTML=`<section class="hero"><div class="in top"><button class="back">← All sites</button><h1>${esc(s.name)}</h1><p>${s.county?esc(s.county)+' County. ':''}${esc(s.full)}</p></div><div class="one"><div class="ground"></div><div class="facts"><div class="in"><dl>${fact('Water depth from surface',num(n.level),'in')}${fact('Water height in structure',num(high(s,n.level)),'in')}${fact('Bottom, from surface',s.depth==null?'–':num(-s.depth,s.depth*10%1>1e-6?2:1),'in')}${fact('Set point, from surface',num(n.set),'in')}${fact('Valve',valve(n.valve))}${fact('Projected, next 7 days',num(total(o&&o.slice(0,7)),2),'in')}${fact('Last reading',stamp(n.ts))}</dl></div></div></div><div class="time"></div></section><section class="band"><div class="in" id="body"><p class="sub foot" style="margin:0 0 22px">The drawing shows the measured water level, set point and valve status. ${s.depth==null?'The bottom of the structure is a placeholder until its depth is entered. ':''}The boards, pipes, ditch and water table in the field are illustrations, not measurements.</p></div></section>`;
 v.querySelector('.back').onclick=()=>pick('all');replay(v.querySelector('.time'),[s],ground(v.querySelector('.ground'),[s],s));v=v.querySelector('#body');if(s.logger)v.insertAdjacentHTML('beforeend','<p style="margin:0 0 22px"><a href="#sensors">See the sensor readings for this site</a></p>');contact(v,s);
 const [x0,x1]=span(),draw=(title,sub,lines,opt)=>{const y=extent([...lines.map(l=>[s.t,l.v]),...(opt.level||opt.zero?[[[x1],[0]]]:[]),...(opt.level&&s.depth?[[[x1],[s.depth]]]:[])],x0,x1);const c=card(v,title,sub,'wide');if(y&&lines.some(l=>extent([[s.t,l.v]],x0,x1)))chart(plot(c),s,lines,{y,...opt});else c.insertAdjacentHTML('beforeend','<p class="sub">No readings in this period.</p>')};
 if(s.t&&s.levels.length){const L=levelLines(s,true),w=wet(s);draw((s.depth==null?'Water depth (in from the field surface)':'Water height in the control structure (in above its bottom)')+(w.length?' and daily precipitation':''),`${s.depth==null?'':`<p class="sub">The bottom of the structure is ${num(s.depth,s.depth*10%1>1e-6?2:s.depth%1?1:0)} in below the field surface.</p>`}${w.length?`<p class="sub">Precipitation in this period: ${num(w.reduce((a,b)=>a+b,0),2)} in. ${rainNote}</p>`:''}<div class="lg">${L.map(l=>`<span><i ${l.ref?'class="d"':`style="border-color:${l.color}"`}></i>${esc(l.name)}</span>`).join('')}${s.valve?'<span><i class="b"></i>Valve open</span>':''}${rainKey(w.length)}<span><i style="border-color:var(--ink2);border-width:1px"></i>Field surface${s.depth==null?' (0)':''}</span></div>`,L,{h:380,level:true,valve:!!s.valve,rain:w.length?Math.max(...w):null})}
 if(s.logger){const a=document.createElement('section'),b=document.createElement('section');a.className='band water';a.id='sensors';b.className='band';a.innerHTML=b.innerHTML='<div class="in"></div>';v.parentNode.after(a,b);sensors(a.firstChild,s);v=b.firstChild}
 if(o&&o.length){const c=card(v,`Projected precipitation, next ${o.length} days (in)`,`<p class="sub">${range(o)}. Total ${num(total(o),2)} in, of which ${num(total(o.slice(0,7)),2)} in falls in the first 7 days. The paler bars are days 8 to 14, when amounts are much less certain.</p>`,'wide');rain(plot(c),s,o);
  c.insertAdjacentHTML('beforeend',`<p class="sub foot">${credit()}</p><details><summary>Show the forecast as a table</summary><div class="scroll"><table><thead><tr><th>Day</th><th>Projected (in)</th><th>Chance</th></tr></thead><tbody>${o.map(q=>`<tr><td>${iso(q.d,{weekday:'short',month:'short',day:'numeric'})}</td><td>${num(q.p,2)}</td><td>${q.c==null?'–':q.c+'%'}</td></tr>`).join('')}</tbody></table></div></details>`)}
 if(!s.t)return;
 for(const [c,q] of Object.entries(s.series).filter(([,q])=>q.kind=='flow'||q.kind=='other').sort((a,b)=>(a[1].kind=='other')-(b[1].kind=='other')))draw(c,'',[{name:c,v:q.v,color:'var(--s1)'}],{h:200,zero:q.kind=='flow'});
 const cols=Object.keys(s.series),by=new Map();s.t.forEach((t,i)=>{if(t<x0)return;const d=Math.floor(t/24);if(!by.has(d))by.set(d,cols.map(()=>[0,0]));cols.forEach((c,k)=>{const q=s.series[c].v[i];if(q!=null){by.get(d)[k][0]+=q;by.get(d)[k][1]++}})});
 v.insertAdjacentHTML('beforeend',`<details><summary>Show daily average readings as a table</summary><div class="scroll"><table><thead><tr><th>Day</th>${cols.map(c=>`<th>${esc(c)}</th>`).join('')}${s.depth==null||!s.levels.length?'':'<th>Water height in structure</th>'}${P[s.id]?'<th>Precipitation, day total (in)</th>':''}</tr></thead><tbody>${[...by].reverse().map(([d,r])=>`<tr><td>${day(d*24,{month:'short',day:'numeric',year:'numeric'})}</td>${r.map(([a,n])=>`<td>${n?num(a/n,1):'–'}</td>`).join('')}${s.depth==null||!s.levels.length?'':`<td>${(([a,n])=>num(n?high(s,a/n):null))(r[cols.indexOf(s.levels[0])])}</td>`}${P[s.id]?`<td>${num(P[s.id][d],2)}</td>`:''}</tr>`).join('')}</tbody></table></div></details>`)}
function pick(id){panel=null;site=String(id);$('site').value=site;clock=null;render();scrollTo(0,0)}
function render(){const v=$('view');clearInterval(timer);timer=null;v.innerHTML='';$('tip').style.display='none';[...$('range').children].forEach(b=>b.setAttribute('aria-pressed',b.dataset.d==days));site=='all'?overview(v):detail(v,D.sites.find(s=>s.id==site))}
$('made').textContent='Readings updated '+D.made+'.';$('note').textContent=D.note||'';$('flags').innerHTML=D.flags.map(([k,t])=>`<li class="${k}"><div class="in" style="display:flex;gap:10px;width:100%">${icon(k)}<span>${esc(t)}</span></div></li>`).join('');
$('site').innerHTML='<option value="all">All sites</option>'+D.sites.map(s=>`<option value="${s.id}">${esc(s.name)}</option>`).join('');$('site').onchange=e=>pick(e.target.value);$('home').onclick=()=>pick('all');
const have=(last-first)/24,R=[[7,'7 days'],[14,'14 days'],[30,'30 days'],[90,'90 days'],[0,'All']].filter(([d],i)=>i<2||(d?have>d:have>15));
$('range').innerHTML=R.map(([d,t])=>`<button data-d="${d}">${t}</button>`).join('');$('range').onclick=e=>{if(e.target.dataset.d){days=+e.target.dataset.d;render()}};
let rt,rw=innerWidth;addEventListener('resize',()=>{if(innerWidth==rw)return;rw=innerWidth;clearTimeout(rt);rt=setTimeout(render,150)});render();
// Refresh the precipitation, past and projected, whenever the page is opened. Offline, or where this is blocked, the saved amounts stay.
(async()=>{const q=D.sites.filter(s=>s.lat!=null);if(!q.length)return;try{
 const back=Math.min(92,Math.max(1,Math.ceil(Date.now()/864e5-first/24)+1)),u='https://api.open-meteo.com/v1/forecast?latitude='+q.map(s=>s.lat)+'&longitude='+q.map(s=>s.lon)+'&daily=precipitation_sum,precipitation_probability_max&precipitation_unit=inch&timezone=America%2FNew_York&forecast_days=16&past_days='+back;
 const r=await fetch(u);if(!r.ok)return;let j=await r.json();j=Array.isArray(j)?j:[j];if(j.length!=q.length)return;
 const t=new Intl.DateTimeFormat('sv-SE',{timeZone:'America/New_York',dateStyle:'short',timeStyle:'short'}).format(new Date()).replace(' ','T');
 if(!j[0].daily.time.includes(t.slice(0,10)))return;
 F={made:t,days:j[0].daily.time,sites:Object.fromEntries(q.map((s,i)=>[s.id,{p:j[i].daily.precipitation_sum,c:j[i].daily.precipitation_probability_max}]))};
 addRain({made:t,days:F.days,sites:Object.fromEntries(q.map((s,i)=>[s.id,j[i].daily.precipitation_sum]))});render()}catch(e){}})();
}
// A saved copy has its readings inside it. The page on the web loads the newest ones every time it is opened or reloaded.
(async()=>{let d=JSON.parse(document.getElementById('data').textContent);if(!d){const v=document.getElementById('view'),say=t=>v.innerHTML=`<section class="band"><div class="in"><p role="status">${t}</p></div></section>`;say('Loading the latest readings…');
 try{const r=await fetch('data.json?t='+Date.now(),{cache:'no-store'});if(!r.ok)throw 0;d=await r.json()}catch(e){say('The readings could not be loaded. Check your connection, then reload the page.');return}
 const h=(Date.now()/1000-d.at)/3600;if(h>6)d.flags.unshift(['warning',`The readings have not been updated for ${h<48?Math.round(h)+' hours':Math.round(h/24)+' days'}. The hourly update on GitHub may have stopped.`]);
 v.innerHTML=''}start(d)})();
</script></body></html>"""


# ------------------------------------------------------------------- schedule

DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]


def schedule(day="MON", at="07:00"):
    day = day.upper()[:3]
    if day not in DAYS or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at):
        raise Problem("Use for example:  schedule --day MON --time 07:00")
    hh, mm = at.split(":")
    if WIN:
        full = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][DAYS.index(day)]
        q = lambda s: "'" + str(s).replace("'", "''") + "'"
        arg = f'"{SCRIPT}" run'
        ps = (f"$a=New-ScheduledTaskAction -Execute {q(venv_python(True))} -Argument {q(arg)};"
              f"$t=New-ScheduledTaskTrigger -Weekly -DaysOfWeek {full} -At {at};"
              "$s=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries;"
              f"Register-ScheduledTask -TaskName {TASK} -Action $a -Trigger $t -Settings $s -Force -ErrorAction Stop | Out-Null")
        subprocess.check_call(["powershell", "-NoProfile", "-Command", ps])
    elif MAC:
        import plistlib
        plist = Path.home() / "Library/LaunchAgents" / f"local.{TASK}.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(plistlib.dumps({
            "Label": f"local.{TASK}", "ProgramArguments": [str(venv_python()), str(SCRIPT), "run"],
            "StartCalendarInterval": {"Weekday": (DAYS.index(day) + 1) % 7, "Hour": int(hh), "Minute": int(mm)}}))
        subprocess.call(["launchctl", "unload", str(plist)], stderr=subprocess.DEVNULL)
        subprocess.check_call(["launchctl", "load", str(plist)])
    else:
        line = f'{int(mm)} {int(hh)} * * {(DAYS.index(day) + 1) % 7} "{venv_python()}" "{SCRIPT}" run # {TASK}'
        set_cron(line)
    print(f"The weekly run is on: every {day} at {at}.")


def set_cron(line):
    old = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout.splitlines()
    new = [l for l in old if not l.endswith(f"# {TASK}")] + ([line] if line else [])
    subprocess.run(["crontab", "-"], input="\n".join(new) + "\n", text=True, check=True)


def unschedule():
    if WIN:
        subprocess.call(["schtasks", "/Delete", "/TN", TASK, "/F"])
    elif MAC:
        plist = Path.home() / "Library/LaunchAgents" / f"local.{TASK}.plist"
        if plist.exists():
            subprocess.call(["launchctl", "unload", str(plist)])
            plist.unlink()
    else:
        set_cron(None)
    print("The weekly run is off.")


# ----------------------------------------------------------------------- main

def run(args, cfg, skip=None):
    db = open_db()
    failed = None
    try:
        if skip:
            raise SignInProblem(skip)
        problems = fetch(db, cfg, args.since, args.show)
    except Exception as e:
        failed = e
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        msg = str(e).splitlines()[0] if str(e) else type(e).__name__
        problems = [f"The last run failed ({datetime.now():%b %d}), so the graphs may be out of date. {msg}"]
    try:
        problems += fetch_loggers(db, cfg, args.since)      # also when the drainage website failed
    except Exception as e:
        problems.append("The sensors could not be updated: " + (str(e).splitlines() or [type(e).__name__])[0])
    db.execute("INSERT OR REPLACE INTO info VALUES('problems',?)", (json.dumps(problems),))
    db.commit()
    if not failed:
        write_site_csvs(db)
    write_sensor_csvs(db, cfg)
    build(db, cfg)
    log(f"Dashboard: {DASHBOARD}")
    if cfg["open_dashboard_after_run"] and not args.quiet:
        webbrowser.open(DASHBOARD.as_uri())
    if failed:
        raise failed if isinstance(failed, Problem) else Problem(problems[0])


def cloud(args, cfg):
    """One update on GitHub. Always writes the page, with whatever could be fetched."""
    if not CLOUD:
        raise Problem("This command is for GitHub. On your computer, use:  python smart_drainage.py run")
    # The page and its data are public, so contacts never go into them, even if someone adds them to the settings.
    cfg = {**cfg, **{k: DEFAULTS[k] for k in ("farmers", "your_name", "your_email")}, "open_dashboard_after_run": False}
    db = open_db()
    for sid, ts, v in db.execute("SELECT site,ts,vals FROM readings WHERE vals LIKE '%Timer 1 Active%'").fetchall():
        db.execute("UPDATE readings SET vals=? WHERE site=? AND ts=?", (json.dumps(measurements(json.loads(v))), sid, ts))
    db.commit()
    # A wrong password is not tried again every hour, because that could lock the account.
    held = db.execute("SELECT v FROM info WHERE k='signin_failed'").fetchone()
    wait = held and float(held[0]) + 86400 > time.time() and os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
    try:
        run(args, cfg, skip="Sign-in failed earlier, so it is only tried once a day. Check the two SMART_DRAINAGE secrets on "
                            "GitHub, then use Run workflow to try again now." if wait else None)
        db.execute("DELETE FROM info WHERE k='signin_failed'")
    except SignInProblem:
        if not wait:
            db.execute("INSERT OR REPLACE INTO info VALUES('signin_failed',?)", (str(time.time()),))
    except Problem:
        pass                                    # already on the page as a warning
    db.commit()
    out = HOME / "public"
    out.mkdir(exist_ok=True)
    (out / "index.html").write_text(page_html("null"), encoding="utf-8")
    data = payload(db, cfg)
    # The page asks Open-Meteo itself each time it opens, so a missed update here does not matter to the reader.
    data["flags"] = [f for f in data["flags"] if not f[1].startswith("The precipitation data")]
    (out / "data.json").write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    db.execute("VACUUM")
    db.close()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["setup", "run", "report", "schedule", "unschedule", "login", "zentra", "forget", "cloud"])
    p.add_argument("--from", dest="since", type=date.fromisoformat, metavar="YYYY-MM-DD")
    p.add_argument("--show", action="store_true", help="show the browser window")
    p.add_argument("--quiet", action="store_true", help="do not open the dashboard afterwards")
    p.add_argument("--day", default="MON")
    p.add_argument("--time", default="07:00")
    a = p.parse_args()
    if a.command == "setup" and not in_venv():
        install()
        reexec(sys.argv[1:])
    if a.command in ("run", "login", "zentra", "forget") and not in_venv() and venv_python().exists():
        reexec(sys.argv[1:])
    if a.command == "cloud":
        return cloud(a, settings())
    if not SCRIPT.exists():
        raise Problem("Run this first:  python smart_drainage.py setup")
    cfg = settings()
    if a.command == "setup":
        save_login()
        if cfg["loggers"]:
            save_token(optional=True)
        print(f"\nFirst run: the last {cfg['first_run_days']} days for every site. This can take several minutes.\n")
        run(a, cfg)
        if input(f"\nRun this by itself every week ({a.day} {a.time})? [Y/n] ").strip().lower() in ("", "y", "yes"):
            schedule(a.day, a.time)
    elif a.command == "run":
        run(a, cfg)
    elif a.command == "report":
        print("Dashboard:", build(open_db(), cfg))
    elif a.command == "schedule":
        schedule(a.day, a.time)
    elif a.command == "unschedule":
        unschedule()
    elif a.command == "login":
        save_login()
    elif a.command == "zentra":
        save_token()
    elif a.command == "forget":
        forget_login()


if __name__ == "__main__":
    try:
        main()
    except Problem as e:
        try:
            log(f"PROBLEM: {e}")
        finally:
            sys.exit(1)
    except subprocess.CalledProcessError as e:
        log(f"PROBLEM: a step failed: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)

#!/usr/bin/env python3
"""The kit's own engine: the Google Maps scraper's HTTP API and web UI, on this machine only.

    python3 engine/serve.py               # port from SCRAPER_PORT (environment, then .env), default 8080
    python3 engine/serve.py --port 8190

Normally started by `python3 scripts/engine.py start`, or by `docker compose up -d` (the Dockerfile). It speaks the API of the engine the kit used
before (POST/GET/DELETE /api/v1/jobs, /api/v1/jobs/{id}/download, the same job body and "Status"
values), so scripts/scrape.py, the skill and the slash commands work unchanged; jobs also carry Error
and Progress, resume after a restart, and download as CSV or JSON. It listens on
127.0.0.1 (and ::1) only, or on 0.0.0.0 inside the Docker image, where Docker publishes the port on
the host's 127.0.0.1 only. Either way it refuses a foreign Host (DNS rebinding, 421) or Origin (cross-site
posts, 403); with SCRAPER_API_KEY set it also wants that X-API-Key (401). No telemetry: it talks to
Google Maps, for email or socials jobs to the businesses' own websites, and for verify_emails jobs
to Google's public DNS (dns.google), nothing else.
Standard library only.
"""
import argparse, csv, gzip, hmac, html, io, json, os, re, secrets, signal, socket, socketserver, sqlite3, sys, threading, unicodedata, zlib
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser, jobs, ui_text  # noqa: E402

for _stream in (sys.stdout, sys.stderr):  # ✓ and accented names on a Windows cp1252 console
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

VERSION = "2.5.2"
MARK = f"gmskit-engine/{VERSION}"  # X-Engine header: tells scripts/engine.py this engine from others
REPO = "https://github.com/Mahanaicoach/google-maps-scraper-kit"
# The web UI's sponsor box: the browser reads this static file from GitHub (cached a day, no
# tracking), so the sponsors it lists change without anyone updating their copy of the kit.
SPONSORS = "https://raw.githubusercontent.com/Mahanaicoach/google-maps-scraper-kit/master/assets/sponsors/sponsors.json"
# The web UI's update notice: the browser asks GitHub for the kit's latest release once a day (a
# public JSON endpoint, nothing about the user in the request) and shows a line when it is newer
# than this copy. Nothing updates itself: the line says to run scripts/update.sh.
RELEASES = "https://api.github.com/repos/Mahanaicoach/google-maps-scraper-kit/releases/latest"
# The web UI's What and Where boxes offer only these, so nobody searches for a business type or a
# place that does not exist: presets/business-types.json (hand-picked; add a niche there) and
# presets/cities.tsv.gz (GeoNames cities1000, CC BY 4.0: name, region, country code, lat, lon, biggest first).
# What also offers Google Business Profile's category names (4,053, US English) from
# lobstrio/google-business-categories, pinned to one commit. The browser loads that list from GitHub,
# like the sponsor box; the kit ships no copy, because that repository has no licence file.
CATEGORIES = ("https://raw.githubusercontent.com/lobstrio/google-business-categories/"
              "4ee1c4788d07c812a32986177c2a51c28957062f/data/google-business-categories.txt")
PRESETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets")


def load_types(folder=None):
    """The What list; [] with one warning when the file is missing or broken, so the API and the scripts
    still work (only the web UI's What box is empty)."""
    try:
        with open(os.path.join(folder or PRESETS, "business-types.json"), encoding="utf-8") as f:
            types = json.load(f)
        if not isinstance(types, list) or not all(isinstance(t, str) for t in types):
            raise ValueError("not a list of names")
        return types
    except (OSError, ValueError) as e:
        print(f"presets/business-types.json unusable ({e.__class__.__name__}): the What box will be empty", file=sys.stderr)
        return []


TYPES = load_types()
TYPES_JS = json.dumps(TYPES).replace("</", "<\\/")  # the What list, inlined in the page script
I18N_JS = json.dumps(ui_text.TEXT, ensure_ascii=False).replace("</", "<\\/")  # the page's English and Arabic text
_cities, _cities_lock = None, threading.Lock()
ENV_KEYS = ("SCRAPER_PORT", "SCRAPER_API_KEY", "SCRAPER_HEADLESS")
MAX_BODY = 1 << 20
LOCAL = r"(localhost|127\.0\.0\.1|\[::1\])"
HOST_OK = re.compile(rf"^{LOCAL}(:\d{{1,5}})?$", re.I)
ORIGIN_OK = re.compile(rf"^https?://{LOCAL}(:\d{{1,5}})?$", re.I)
JOB_PATH = re.compile(r"^/api/v1/jobs/([0-9a-f-]{36})(/download)?$")
JOB_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_log_lock = threading.Lock()
_REPLIED = object()  # body() answered the request itself (a bad body)


def file_name(job, jid):
    """"bakery-in-portland-or-c063a815": the job's search, then the start of its id; the web UI names
    its downloads the same way (fileName in PAGE)."""
    s = unicodedata.normalize("NFKD", (job or {}).get("Name") or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return (re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:60] or "results") + "-" + jid[:8]


FOLD = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ı": "i", "ß": "ss", "æ": "ae", "œ": "oe", "þ": "th"})


def fold(s):
    """"sao paulo sp br" for "São Paulo, SP, BR": accents dropped (also ł, ø, ı...), lower case, punctuation
    as single spaces."""
    s = "".join(c for c in unicodedata.normalize("NFKD", s.lower().translate(FOLD)) if not unicodedata.combining(c))
    return " ".join(re.sub(r"[\W_]+", " ", s).split())


def cities():
    """Every city as one "folded label<TAB>label<TAB>lat<TAB>lon<TAB>country" line, biggest first. Read on the
    first lookup, then kept (about 35 MB)."""
    global _cities
    with _cities_lock:
        if _cities is None:
            rows = []
            try:
                with gzip.open(os.path.join(PRESETS, "cities.tsv.gz"), "rt", encoding="utf-8") as f:
                    for line in f:
                        name, admin, cc, lat, lon = line.rstrip("\n").split("\t")
                        label = ", ".join([name] + ([admin] if admin and admin != name else []) + [cc])
                        rows.append("\t".join((fold(label), label, lat, lon, cc)))
            except (OSError, EOFError, ValueError, zlib.error) as e:  # missing, truncated, corrupt or odd file: what was read, once
                log(f"presets/cities.tsv.gz unusable after {len(rows)} cities ({e.__class__.__name__})")
            _cities = rows
    return _cities


def find_cities(q, limit=20):
    """The biggest cities whose "name, region, country" starts with q; with no q, the biggest in the US."""
    raw, q, out = q.strip(), fold(q), []
    if raw and not q:  # punctuation only: nothing can start with it
        return out
    for row in cities():  # ponytail: a linear scan, about 30 ms; a prefix index if lookups ever lag
        if row.startswith(q) if q else row.endswith("\tUS"):
            _, label, lat, lon, cc = row.split("\t")
            out.append({"label": label, "lat": lat, "lon": lon, "country": cc})
            if len(out) == limit:
                break
    return out


def log(msg):
    """One line on stderr with a UTC timestamp and its offset. Counts only, never scraped values.
    A log that cannot be written (full disk, closed stderr) is dropped, never raised."""
    with _log_lock:
        try:
            print(f"{jobs.utc_now()} {msg}", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass


def env_value(v):
    """A .env value: quotes stripped, a trailing " # comment" dropped unless it sits inside the quotes
    (then docker compose keeps it too). Same rule as scripts/scrape.py."""
    v = v.strip()
    if v[:1] in ("\"", "'") and v[0] in v[1:]:
        return v[1:v.index(v[0], 1)]
    return v.split(" #", 1)[0].strip()


def read_env():
    """SCRAPER_PORT, SCRAPER_API_KEY and SCRAPER_HEADLESS: the environment wins, then the kit's .env (last line wins,
    as in docker compose and scripts/scrape.py)."""
    found = {}
    try:
        with open(os.path.join(browser.KIT, ".env"), encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                k, sep, v = line.strip().removeprefix("export ").partition("=")
                if sep and k.strip() in ENV_KEYS:
                    found[k.strip()] = env_value(v)
    except OSError:
        pass
    return {k: os.environ.get(k, found.get(k, "")) for k in ENV_KEYS}


JOB_PROPS = {
    "name": {"type": "string", "description": "any label"},
    "keywords": {"type": "array", "items": {"type": "string"}, "description": "searches, run one after another"},
    "lang": {"type": "string", "description": "2-letter interface language, e.g. en (category names, hours text)"},
    "country": {"type": "string", "description": "2-letter country Google ranks and formats results for, e.g. us "
                                                 "(default: the country of this machine's IP)"},
    "lat": {"type": "string", "description": "the map's centre, e.g. \"30.2672\"; send lat and lon both, or neither "
                                             "(then Google places the search by the keyword, e.g. \"cafes in Austin TX\")"},
    "lon": {"type": "string", "description": "e.g. \"-97.7431\""},
    "max_time": {"type": "integer", "description": "seconds"},
    "depth": {"type": "integer", "description": "result batches per keyword, about 20 places each (default 1)"},
    "zoom": {"type": "integer", "description": "map zoom 1-21 (default 15)"},
    "email": {"type": "boolean", "description": "visit each website's homepage for emails"},
    "verify_emails": {"type": "boolean", "description": "with email: check each address's domain over DNS (dns.google), "
                                                       "drop domains that do not exist, add email_host"},
    "browser_sites": {"type": "boolean", "description": "optional Playwright retry when HTTP finds no email or social links; adds website_fetch_status"},
    "socials": {"type": "boolean", "description": "visit each website's homepage for Instagram, Facebook, LinkedIn, "
                                                 "TikTok, YouTube, X, Snapchat and WhatsApp links"},
    "reviews_max": {"type": "integer", "description": "0-5 reviews per place from its panel, one page load per place (headless supported)"},
    "proxies": {"type": "array", "items": {"type": "string"},
                "description": "http(s)://[user:pass@]host:port or socks5://host:port; one per keyword in turn, "
                               "and the next one when Google refuses a keyword"},
    "radius": {"type": "integer", "description": "accepted, not used"},
    "fast_mode": {"type": "boolean", "description": "accepted, not used"},
}
OPENAPI = {
    "openapi": "3.0.3",
    "info": {"title": "Google Maps Scraper Kit engine", "version": VERSION,
             "description": "Local only. Create a job, poll its Status until ok or failed (Progress says how far "
                            "it is), download the CSV or JSON. A job the engine was stopped in the middle of "
                            f"resumes from its last finished keyword on the next start. Source and docs: {REPO}"},
    "paths": {
        "/api/v1/jobs": {
            "get": {"summary": "List jobs, newest first (null when there are none)"},
            "post": {"summary": "Create a job; returns 201 {\"id\": \"<uuid>\"}, or 422 {\"code\", \"message\"}",
                     "requestBody": {"content": {"application/json": {"schema": {
                         "type": "object", "required": ["name", "keywords", "lang", "max_time"],
                         "properties": JOB_PROPS}}}}}},
        "/api/v1/jobs/{id}": {
            "get": {"summary": "One job: ID, Name, Date, Status (pending, working, ok, failed), Data (proxy "
                               "passwords masked), Error, Progress (keywords_done, keywords_total, places, percent, "
                               "stage: queued, search, reviews, websites or done)"},
            "delete": {"summary": "Delete a job and its results (stops it if it is running)"}},
        "/api/v1/jobs/{id}/download": {"get": {"summary": "The job's CSV, the rows so far while it works; "
                                                          "?format=leads for the 8 lead fields and socials with junk "
                                                          "emails dropped, as scripts/scrape.py writes them; "
                                                          "?format=json for a JSON array of the same rows"}},
        "/api/v1/cities": {"get": {"summary": "Up to 20 cities for the web UI's Where box, each {label, lat, lon, "
                                              "country}: ?q=aus gives the biggest whose \"name, region, country\" "
                                              "starts with it, no q the biggest US cities (GeoNames, CC BY 4.0)"}},
        "/api/openapi.json": {"get": {"summary": "This description as OpenAPI JSON (the page at /api/docs shows it)"}},
    },
}


def docs_page(nonce):
    """/api/docs: OPENAPI as a plain HTML page (no scripts, nothing loaded from elsewhere)."""
    e = html.escape
    out = [f"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
           "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"><title>Engine API</title>"
           f"<style nonce=\"{nonce}\">:root {{ color-scheme: light dark; }} body {{ margin: 0 auto; max-width: 960px; "
           "padding: 16px; font: 15px/1.45 system-ui, -apple-system, Segoe UI, sans-serif; }} code {{ font-size: .95em; }} "
           "table {{ width: 100%; border-collapse: collapse; }} th, td {{ text-align: left; vertical-align: top; "
           "padding: 4px 6px; border-bottom: 1px solid #8884; }} .m {{ font-weight: 600; }}</style></head><body>",
           f"<h1>{e(OPENAPI['info']['title'])} {e(VERSION)}</h1><p>{e(OPENAPI['info']['description'])}</p>",
           "<p><a href=\"/\">Web UI</a> · <a href=\"/api/openapi.json\">OpenAPI JSON</a> · "
           "With SCRAPER_API_KEY set, send it as an <code>X-API-Key</code> header.</p>"]
    for path, ops in OPENAPI["paths"].items():
        for method, op in ops.items():
            out.append(f"<h2><span class=\"m\">{e(method.upper())}</span> <code>{e(path)}</code></h2><p>{e(op['summary'])}</p>")
            schema = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
            if schema:
                out.append("<table><tr><th>Field</th><th>Type</th><th>Required</th><th>Meaning</th></tr>")
                for name, prop in schema["properties"].items():
                    out.append(f"<tr><td><code>{e(name)}</code></td><td>{e(prop['type'])}</td>"
                               f"<td>{'yes' if name in schema['required'] else ''}</td>"
                               f"<td>{e(prop.get('description', ''))}</td></tr>")
                out.append("</table>")
    out.append("</body></html>")
    return "".join(out)


PAGE = """<!doctype html>
<html lang="en" dir="ltr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>Google Maps Scraper Kit</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 24 24%27%3E%3Cpath fill=%27%230b7a5b%27 d=%27M12 2a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7zm0 9.5a2.5 2.5 0 1 1 0-5 2.5 2.5 0 0 1 0 5z%27/%3E%3C/svg%3E">
<script nonce="{nonce}">(function () {{  // the page's language and direction before it paints: the saved choice, else the browser's
  var l = ''; try {{ l = localStorage.getItem('gmskit-ui-lang') || ''; }} catch (e) {{}}
  if (l !== 'ar' && l !== 'en') l = String(navigator.language || '').toLowerCase().indexOf('ar') === 0 ? 'ar' : 'en';
  document.documentElement.lang = l; document.documentElement.dir = l === 'ar' ? 'rtl' : 'ltr';
}})();</script>
<style nonce="{nonce}">
/* Light "liquid glass": translucent panels over a soft colour field, blurred and saturated behind,
   with a bright top edge. Opaque panels when the browser cannot blur or the user asks for less
   transparency. Logical properties throughout, so Arabic mirrors the layout (dir="rtl"). */
:root {{ color-scheme: light;
  --ink: #12161c; --soft: #465063; --faint: #6a7385; --rule: rgb(18 22 28 / .10); --line: rgb(18 22 28 / .14);
  --go: #0a7a5c; --go-deep: #075e46; --go-tint: rgb(10 122 92 / .12); --ring: #1a66d9; --bad: #b42318; --warn: #8a5a00;
  --glass: rgb(255 255 255 / .56); --glass-hi: rgb(255 255 255 / .74); --field: rgb(255 255 255 / .78);
  --edge: rgb(255 255 255 / .9); --edge-lo: rgb(255 255 255 / .35);
  --lift: 0 1px 2px rgb(16 24 40 / .05), 0 18px 50px -16px rgb(28 40 72 / .28);
  --blur: blur(26px) saturate(175%);
  --sans: ui-sans-serif, system-ui, -apple-system, "SF Pro Text", "Segoe UI Variable Text", "Segoe UI", "SF Arabic",
    "Noto Sans Arabic", "Geeza Pro", Tahoma, Roboto, sans-serif;
  --display: ui-sans-serif, system-ui, -apple-system, "SF Pro Display", "Segoe UI Variable Display", "Segoe UI", "SF Arabic",
    "Noto Sans Arabic", "Geeza Pro", Tahoma, Roboto, sans-serif;
  --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace; }}
* {{ box-sizing: border-box; }}
html {{ background: #eef2f6; }}
body {{ margin: 0; min-height: 100vh; color: var(--ink); font: 16px/1.55 var(--sans); -webkit-font-smoothing: antialiased; }}
body::before {{ content: ""; position: fixed; inset: 0; z-index: -1; pointer-events: none;
  background:
    radial-gradient(60vmax 46vmax at 0% 0%, #c4f0de 0%, rgb(196 240 222 / 0) 62%),
    radial-gradient(52vmax 44vmax at 100% 6%, #d3e2ff 0%, rgb(211 226 255 / 0) 60%),
    radial-gradient(48vmax 48vmax at 86% 100%, #ffe1cf 0%, rgb(255 225 207 / 0) 60%),
    radial-gradient(44vmax 40vmax at 6% 92%, #eadcff 0%, rgb(234 220 255 / 0) 60%), #eef2f6; }}
:lang(ar) body {{ line-height: 1.75; }}
:lang(ar) * {{ letter-spacing: 0 !important; }}  /* spacing breaks Arabic letter joining */
main {{ max-width: 920px; margin: 0 auto; padding: 0 18px 72px; }}
a {{ color: inherit; text-underline-offset: 3px; }} a:hover {{ color: var(--go); }}
.mono, code {{ font-family: var(--mono); font-size: .86em; }}
code {{ padding: 1px 6px; border-radius: 6px; background: rgb(18 22 28 / .06); }}
.soft {{ color: var(--soft); font-size: .875rem; }} .sr {{ position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }}
[hidden] {{ display: none !important; }}

/* glass surfaces */
.glass, .update {{ position: relative; isolation: isolate; background: var(--glass); -webkit-backdrop-filter: var(--blur); backdrop-filter: var(--blur);
  border: 1px solid var(--edge); border-radius: 26px; box-shadow: inset 0 1px 0 var(--edge), inset 0 -1px 0 var(--edge-lo), var(--lift); }}
.glass::before, .update::before {{ content: ""; position: absolute; inset: 0; z-index: -1; border-radius: inherit; pointer-events: none;
  background: linear-gradient(150deg, rgb(255 255 255 / .6) 0%, rgb(255 255 255 / .08) 38%, rgb(255 255 255 / 0) 62%, rgb(255 255 255 / .22) 100%); }}
.card {{ margin-top: 18px; padding: 24px; }}
.card > h2 {{ margin: 0 0 4px; font: 650 1.2rem/1.3 var(--display); letter-spacing: -.01em; }}
.card > .lead {{ margin: 0 0 18px; }}

/* top bar */
.top {{ position: sticky; top: 12px; z-index: 20; display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px;
  margin: 12px 0 0; padding: 10px 10px 10px 18px; padding-inline: 18px 10px; border-radius: 999px; background: var(--glass-hi); }}
.brand {{ display: flex; align-items: center; gap: 10px; min-width: 0; margin-inline-end: auto; }}
.mark {{ flex: none; display: grid; place-items: center; width: 34px; height: 34px; border-radius: 11px; color: #fff;
  background: linear-gradient(160deg, #13a37c, var(--go-deep)); box-shadow: inset 0 1px 0 rgb(255 255 255 / .45), 0 4px 12px -4px rgb(7 94 70 / .6); }}
h1 {{ margin: 0; font: 680 1.08rem/1.2 var(--display); letter-spacing: -.01em; }}
.top nav {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: .9rem; }}
.pill {{ display: inline-flex; align-items: center; gap: 6px; min-height: 36px; padding: 6px 12px; border-radius: 999px; color: var(--soft);
  text-decoration: none; border: 1px solid transparent; }}
a.pill:hover {{ color: var(--ink); background: rgb(255 255 255 / .6); border-color: var(--edge); }}
.ver {{ font-family: var(--mono); font-size: .8rem; background: rgb(18 22 28 / .05); }}

/* hero */
.hero {{ padding: 34px 6px 4px; }}
.hero p {{ max-width: 46ch; margin: 0; color: var(--soft); font: 500 1.06rem/1.55 var(--display); }}
.update {{ margin-top: 18px; padding: 14px 18px; font-size: .92rem; border-radius: 18px; }}
.update b {{ font-weight: 650; }}

/* buttons */
button {{ font: inherit; min-height: 40px; padding: 8px 16px; color: var(--ink); cursor: pointer; border-radius: 999px;
  background: var(--glass-hi); border: 1px solid var(--line); box-shadow: inset 0 1px 0 var(--edge), 0 1px 2px rgb(16 24 40 / .06);
  transition: background-color .15s, border-color .15s, box-shadow .15s, transform .1s; }}
button:hover {{ background: #fff; border-color: rgb(18 22 28 / .22); }}
button:active {{ transform: scale(.98); }}
button:disabled {{ opacity: .6; cursor: progress; transform: none; }}
button.primary {{ min-height: 50px; padding: 12px 30px; color: #fff; font-weight: 650; border-color: var(--go-deep);
  background: linear-gradient(180deg, var(--go) 0%, var(--go-deep) 100%);
  box-shadow: inset 0 1px 0 rgb(255 255 255 / .35), inset 0 -1px 0 rgb(0 0 0 / .12), 0 10px 24px -10px rgb(7 94 70 / .75); }}
button.primary:hover {{ background: linear-gradient(180deg, #0b8564 0%, #06523d 100%); }}
.lang-btn {{ min-height: 36px; padding: 6px 14px; font-weight: 600; }}
:focus-visible {{ outline: 3px solid var(--ring); outline-offset: 2px; }}
.gh {{ display: inline-flex; align-items: center; gap: 8px; min-height: 40px; padding: 8px 16px; border-radius: 999px; color: #fff;
  background: linear-gradient(180deg, #252a33, #12161c); font-size: .9rem; font-weight: 600; text-decoration: none;
  box-shadow: inset 0 1px 0 rgb(255 255 255 / .18), 0 8px 18px -10px rgb(18 22 28 / .7); transition: filter .15s; }}
.gh:hover {{ color: #fff; filter: brightness(1.25); }} .gh .star {{ color: #f5c518; }} .gh .heart {{ color: #ff6fb5; }}

/* support: star and sponsors */
.support {{ display: grid; gap: 14px; }}
.stars {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; color: var(--soft); font-size: .92rem; }}
.sponsors {{ padding-top: 14px; border-top: 1px solid var(--rule); position: relative; }}
.sp-close {{ position: absolute; top: 8px; inset-inline-end: 0; width: 36px; min-height: 36px; padding: 0; font-size: 1.25rem; line-height: 1;
  color: var(--soft); background: transparent; border-color: transparent; box-shadow: none; }}
.sp-close:hover {{ color: var(--ink); background: rgb(255 255 255 / .7); }}
.sp-head {{ margin: 0 0 6px; margin-inline-end: 44px; color: var(--soft); font-size: .85rem; }}
.sp-ask {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; margin: 12px 0 0; padding-top: 12px;
  border-top: 1px solid var(--rule); color: var(--soft); font-size: .92rem; }}
.sp-grid[hidden] + .sp-ask {{ margin: 0; padding: 0; padding-inline-end: 44px; border: 0; }}  /* no paid sponsor loaded: the ask alone */
.sp-grid {{ display: grid; gap: 6px 14px; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); }}
.sp {{ display: flex; align-items: center; gap: 14px; min-height: 64px; padding: 10px; margin: 0 -10px; color: var(--ink);
  text-decoration: none; border-radius: 16px; transition: background-color .15s; }}
.sp:hover {{ color: var(--ink); background: rgb(255 255 255 / .6); }}
.sp-mark {{ flex: none; display: grid; place-items: center; width: 42px; height: 42px; border-radius: 12px; color: #fff;
  background: var(--brand, var(--go)); font: 700 1.1rem/1 var(--display); box-shadow: inset 0 1px 0 rgb(255 255 255 / .35); }}
.sp:nth-child(2) .sp-mark {{ background: var(--brand, #2b3440); }} .sp:nth-child(3) .sp-mark {{ background: var(--brand, var(--warn)); }}
.sp:nth-child(4) .sp-mark {{ background: var(--brand, #3d5a80); }}  /* neutral per tile, never a guessed brand colour */
.sp-body {{ display: grid; gap: 2px; min-width: 0; }} .sp-body b {{ font: 650 1rem/1.3 var(--display); }}
.sp-line {{ display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3; overflow: hidden; color: var(--soft); font-size: .85rem; line-height: 1.45; }}
.sp-go {{ flex: none; margin-inline-start: auto; color: var(--faint); transition: transform .15s, color .15s; }}
.sp:hover .sp-go {{ color: var(--go); transform: translate(2px, -2px); }}
[dir=rtl] .sp-go {{ transform: scaleX(-1); }} [dir=rtl] .sp:hover .sp-go {{ transform: scaleX(-1) translate(2px, -2px); }}

/* the search form */
#search {{ z-index: 3; }}  /* its suggestion lists open over the cards below */
form {{ display: grid; gap: 16px; }}
.ww {{ display: grid; gap: 14px; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); }}
.pick {{ display: grid; gap: 8px; align-content: start; }}
.pick > label {{ font-size: .9rem; font-weight: 650; }}
.search {{ display: flex; align-items: center; gap: 10px; min-height: 54px; padding: 6px 16px; border-radius: 18px;
  background: var(--field); border: 1px solid var(--line); box-shadow: inset 0 1px 2px rgb(16 24 40 / .06), inset 0 -1px 0 var(--edge); }}
.search:focus-within {{ border-color: var(--ring); outline: 3px solid rgb(26 102 217 / .35); outline-offset: 1px; }}
.search svg {{ flex: none; color: var(--go); }}
.search input {{ flex: 1; min-height: 40px; padding: 0; border: 0; outline: 0; background: transparent; box-shadow: none; font-size: 1.05rem; }}
.box {{ position: relative; }}
.opts {{ position: absolute; z-index: 5; inset-inline: 0; top: calc(100% + 6px); max-height: 290px; overflow-y: auto; margin: 0; padding: 6px;
  list-style: none; border-radius: 18px; background: rgb(255 255 255 / .9); -webkit-backdrop-filter: var(--blur); backdrop-filter: var(--blur);
  border: 1px solid var(--edge); box-shadow: inset 0 1px 0 var(--edge), 0 20px 44px -14px rgb(28 40 72 / .35); }}
.opts li {{ padding: 10px 12px; border-radius: 12px; cursor: pointer; }}
.opts li:hover, .opts li[aria-selected=true] {{ background: var(--go-tint); }}
.tags:empty {{ display: none; }}
.row {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.tag {{ min-height: 36px; padding: 6px 14px; color: var(--go-deep); font-weight: 600; border-color: rgb(10 122 92 / .35); background: rgb(233 248 241 / .85); }}
.tag:hover {{ background: #fff; border-color: var(--go); }}
.hint {{ margin: -4px 4px 0; }}
label {{ display: grid; gap: 6px; font-size: .9rem; font-weight: 600; }}
input {{ font: inherit; font-weight: 400; min-height: 46px; width: 100%; padding: 10px 14px; color: var(--ink);
  background: var(--field); border: 1px solid var(--line); border-radius: 14px; box-shadow: inset 0 1px 2px rgb(16 24 40 / .06); }}
input:hover {{ border-color: rgb(18 22 28 / .26); }}
input:focus-visible {{ border-color: var(--ring); }}
input[type=number] {{ font-family: var(--mono); font-size: .95rem; }}
input::placeholder, textarea::placeholder {{ color: var(--faint); }}
.collect {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 0; padding: 0; border: 0; }}
.collect legend {{ float: inline-start; margin-inline-end: 8px; padding: 12px 0; font-size: .9rem; font-weight: 600; color: var(--soft); }}
.chip {{ display: flex; align-items: center; gap: 10px; min-height: 46px; padding: 8px 16px; font-weight: 500; cursor: pointer;
  border: 1px solid var(--line); border-radius: 999px; background: var(--glass-hi); box-shadow: inset 0 1px 0 var(--edge);
  transition: border-color .15s, background-color .15s; }}
.chip:hover {{ border-color: rgb(18 22 28 / .26); background: #fff; }}
.chip:has(input:checked) {{ border-color: rgb(10 122 92 / .5); background: rgb(233 248 241 / .9); }}
.chip input {{ width: 18px; height: 18px; min-height: 0; margin: 0; padding: 0; accent-color: var(--go); cursor: pointer; box-shadow: none; }}
.collect-choice {{ display: flex; align-items: center; gap: 4px; }}
button.info-button {{ width: 36px; min-height: 36px; padding: 0; font-weight: 700; color: var(--soft); }}
.info-note[popover] {{ width: min(380px, calc(100vw - 40px)); margin: auto; padding: 22px; color: var(--ink); line-height: 1.65; text-align: start;
  border: 1px solid var(--edge); border-radius: 22px; background: rgb(255 255 255 / .86); -webkit-backdrop-filter: var(--blur); backdrop-filter: var(--blur);
  box-shadow: inset 0 1px 0 var(--edge), 0 30px 70px -20px rgb(28 40 72 / .45); }}
.info-note[popover]::backdrop {{ background: rgb(238 242 246 / .35); -webkit-backdrop-filter: blur(4px); backdrop-filter: blur(4px); }}
.info-note strong {{ font: 650 1.02rem/1.3 var(--display); }}
.info-note p {{ margin: 8px 0 0; }}
.sections {{ display: grid; gap: 8px; }}
details {{ border-radius: 18px; background: rgb(255 255 255 / .42); border: 1px solid var(--edge); box-shadow: inset 0 1px 0 var(--edge); }}
details[open] {{ background: rgb(255 255 255 / .55); }}
summary {{ list-style: none; display: flex; align-items: center; justify-content: space-between; gap: 12px; min-height: 52px; padding: 0 18px;
  font-weight: 650; cursor: pointer; border-radius: 18px; }}
summary::-webkit-details-marker {{ display: none; }}
summary::after {{ content: ""; flex: none; width: 9px; height: 9px; margin-top: -4px; border: solid var(--soft); border-width: 0 2px 2px 0;
  transform: rotate(45deg); transition: transform .2s; }}
details[open] summary::after {{ margin-top: 4px; transform: rotate(-135deg); }}
summary:hover {{ color: var(--go); }}
.body {{ display: grid; gap: 14px; align-items: start; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); padding: 4px 18px 20px; }}
.body .soft {{ font-weight: 400; }} .wide {{ grid-column: 1 / -1; }}
.body .chip {{ border-radius: 16px; font-weight: 400; }}
textarea {{ font: .9rem/1.5 var(--mono); min-height: 88px; width: 100%; padding: 10px 14px; color: var(--ink); resize: vertical;
  background: var(--field); border: 1px solid var(--line); border-radius: 14px; box-shadow: inset 0 1px 2px rgb(16 24 40 / .06); }}
.go {{ display: flex; flex-wrap: wrap; align-items: center; gap: 12px 18px; padding-top: 4px; }}
#msg {{ flex: 1 1 260px; margin: 0; min-height: 1.5em; font-size: .95rem; }}
#msg.ok {{ color: var(--go-deep); }} #msg.bad {{ color: var(--bad); }}

/* jobs */
.scroll {{ overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; }}
th, td {{ padding: 14px 0; padding-inline-end: 12px; text-align: start; vertical-align: top; border-bottom: 1px solid var(--rule); }}
th {{ padding-top: 0; color: var(--faint); font: 650 .72rem/1.4 var(--sans); letter-spacing: .08em; text-transform: uppercase; border-bottom-color: var(--line); }}
:lang(ar) th {{ font-size: .82rem; text-transform: none; }}
tbody tr:last-child td {{ border-bottom: 0; }}
td.when {{ font-size: .86rem; font-variant-numeric: tabular-nums; color: var(--soft); white-space: nowrap; }}
.state {{ display: flex; align-items: center; gap: 8px; font-weight: 650; }}
.state::before {{ content: ""; flex: none; width: 9px; height: 9px; border-radius: 50%; background: var(--faint); box-shadow: 0 0 0 3px rgb(18 22 28 / .06); }}
.state.ok::before {{ background: var(--go); box-shadow: 0 0 0 3px var(--go-tint); }}
.state.failed {{ color: var(--bad); }} .state.failed::before {{ background: var(--bad); box-shadow: 0 0 0 3px rgb(180 35 24 / .12); }}
.state.working::before {{ background: #d08a00; box-shadow: 0 0 0 3px rgb(208 138 0 / .16); }}
.count {{ font-size: .86rem; font-variant-numeric: tabular-nums; font-weight: 400; color: var(--soft); }}
progress {{ display: block; width: 100%; max-width: 200px; height: 6px; margin-top: 8px; accent-color: var(--go); }}
.note {{ margin-top: 4px; color: var(--soft); font-size: .85rem; }}
td .row button, td .row .btn {{ min-height: 36px; padding: 6px 13px; font-size: .88rem; }}
a.btn {{ display: inline-flex; align-items: center; min-height: 40px; padding: 8px 16px; color: var(--ink); text-decoration: none;
  border-radius: 999px; background: var(--glass-hi); border: 1px solid var(--line); box-shadow: inset 0 1px 0 var(--edge); }}
a.btn:hover {{ background: #fff; color: var(--ink); }}
a.btn.view {{ color: #fff; font-weight: 650; border-color: var(--go-deep); background: linear-gradient(180deg, var(--go), var(--go-deep)); }}
a.btn.view:hover {{ color: #fff; background: linear-gradient(180deg, #0b8564, #06523d); }}

/* no blur available, or less transparency asked for: solid panels */
@supports not ((backdrop-filter: blur(1px)) or (-webkit-backdrop-filter: blur(1px))) {{
  .glass, .update, .opts, .info-note[popover] {{ background: #fbfcfd; }} }}
@media (prefers-reduced-transparency: reduce) {{
  .glass, .update, .opts, .info-note[popover], details {{ background: #fbfcfd; -webkit-backdrop-filter: none; backdrop-filter: none; }}
  .glass::before, .update::before {{ display: none; }} }}
@media (forced-colors: active) {{ .glass, .update, details, .chip, button, input, textarea, .search {{ border: 1px solid CanvasText; }} }}
@media (max-width: 600px) {{
  main {{ padding: 0 12px 56px; }} .card {{ padding: 18px; border-radius: 22px; }} .top {{ border-radius: 22px; }}
  .hero {{ padding-top: 24px; }} button.primary {{ width: 100%; }}
  thead {{ display: none; }} tr, td {{ display: block; }} tr {{ padding: 12px 0; border-bottom: 1px solid var(--rule); }}
  tbody tr:last-child {{ border-bottom: 0; }} td {{ padding: 2px 0; border: 0; }} td .row {{ margin-top: 8px; }} }}
@media (prefers-reduced-motion: reduce) {{ * {{ transition: none !important; }} }}
</style></head><body><main>
<header class="top glass"><div class="brand"><span class="mark" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 24 24"><path fill="currentColor" d="M12 2a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7zm0 9.5a2.5 2.5 0 1 1 0-5 2.5 2.5 0 0 1 0 5z"/></svg></span>
  <h1 data-i18n="title">Google Maps Scraper Kit</h1></div>
<nav><span class="pill ver" dir="ltr">v{version}</span><a class="pill" href="/api/docs" data-i18n="api_docs">API docs</a>
  <button type="button" class="lang-btn" id="ui-lang" lang="ar" aria-label="Switch the page to Arabic" data-i18n-aria-label="switch_lang">العربية</button></nav></header>
<div class="hero"><p data-i18n="tagline">Local business leads from Google Maps, on your own computer.</p></div>
<div class="update" id="update" role="status" hidden><b><span data-i18n="up_new">A new version is out:</span> <span dir="ltr">v<span id="up-v"></span></span></b>
  <span data-i18n="up_this">This copy is</span> <span dir="ltr">v{version}</span>.
  <a id="up-link" href="{repo}/releases/latest" target="_blank" rel="noopener" data-i18n="up_what">What changed</a> &middot;
  <span data-i18n="up_how">Update with</span> <code dir="ltr">bash scripts/update.sh</code><span data-i18n="up_or">or, in Docker,</span> <code dir="ltr">docker compose up -d --build</code>.</div>
<section class="card glass support" aria-label="GitHub">
<div class="stars"><a class="gh" href="{repo}" target="_blank" rel="noopener"><span class="star"><svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M12 2.5l2.9 6 6.6.8-4.9 4.6 1.3 6.6L12 17.2l-5.9 3.3 1.3-6.6L2.5 9.3l6.6-.8z"/></svg></span><span data-i18n="star">Star on GitHub</span></a>
  <span data-i18n="star_ask">Useful? A star helps other people find this free kit.</span></div>
<aside class="sponsors" id="sponsors" aria-label="Sponsors" data-i18n-aria-label="sponsors"><button type="button" class="sp-close" id="sp-close"
  aria-label="Hide sponsors" data-i18n-aria-label="hide_sponsors">&times;</button>
  <div class="sp-head" id="sp-head" data-i18n="supported_by" hidden>Supported by</div><div class="sp-grid" id="sp-grid" hidden></div>
  <p class="sp-ask"><span data-i18n="sp_ask">Support the upkeep of this free, open-source kit.</span>
    <a class="gh" href="https://github.com/sponsors/Mahanaicoach" target="_blank" rel="noopener"><span class="heart"><svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M12 21s-7.5-4.6-9.6-9.2C1 8.6 2.9 5 6.6 5c2.1 0 3.5 1.2 5.4 3.2C13.9 6.2 15.3 5 17.4 5 21.1 5 23 8.6 21.6 11.8 19.5 16.4 12 21 12 21z"/></svg></span><span data-i18n="sponsor">Sponsor on GitHub</span></a></p>
</aside></section>
<section class="card glass" id="search" aria-labelledby="h-new"><h2 id="h-new" data-i18n="new_search">New search</h2>
<p class="lead soft" data-i18n="hint">Pick from the lists; add as many as you like. Each business type is searched in each city, one job per city.</p>
<form id="f">
  <div class="ww">
    <div class="pick"><label for="what" data-i18n="what">What</label><div class="box">
      <div class="search"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg>
        <input id="what" role="combobox" aria-autocomplete="list" aria-expanded="false" aria-controls="what-opts"
          autocomplete="off" placeholder="e.g. Dentists" data-i18n-placeholder="what_ph"></div>
      <ul class="opts" id="what-opts" role="listbox" aria-label="Business types" data-i18n-aria-label="types" dir="ltr" hidden></ul></div>
      <div class="row tags" id="whats"></div></div>
    <div class="pick"><label for="where" data-i18n="where">Where</label><div class="box">
      <div class="search"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
        stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 21s-7-6.2-7-11.5a7 7 0 0 1 14 0C19 14.8 12 21 12 21z"/>
        <circle cx="12" cy="9.5" r="2.5"/></svg>
        <input id="where" role="combobox" aria-autocomplete="list" aria-expanded="false" aria-controls="where-opts"
          autocomplete="off" placeholder="e.g. Austin" data-i18n-placeholder="where_ph"></div>
      <ul class="opts" id="where-opts" role="listbox" aria-label="Cities" data-i18n-aria-label="cities" dir="ltr" hidden></ul></div>
      <div class="row tags" id="wheres"></div></div>
  </div>
  <fieldset class="collect"><legend data-i18n="collect">Collect</legend>
    <label class="chip"><input type="checkbox" id="email" checked> <span data-i18n="emails">Emails</span></label>
    <div class="collect-choice">
      <label class="chip"><input type="checkbox" id="socials" checked> <span data-i18n="socials">Social accounts</span></label>
      <button type="button" class="info-button" popovertarget="socials-help"
        aria-label="About social accounts and scrape speed" data-i18n-aria-label="about_socials"
        title="Finds social profile links on business websites. Website checks may slow the scrape." data-i18n-title="socials_tip"><span aria-hidden="true">!</span></button>
    </div>
    <div class="collect-choice">
      <label class="chip"><input type="checkbox" id="browser-sites"> <span data-i18n="render">Render websites (Playwright)</span></label>
      <button type="button" class="info-button" popovertarget="browser-help"
        aria-label="About website rendering and scrape speed" data-i18n-aria-label="about_render"
        title="Retries websites with a browser. This can slow the scrape; enable only when needed." data-i18n-title="render_tip"><span aria-hidden="true">!</span></button>
    </div>
    <div id="socials-help" class="info-note" popover role="note" aria-label="Social account collection" data-i18n-aria-label="socials_note">
      <strong data-i18n="socials">Social accounts</strong>
      <p data-i18n="socials_p1">Finds Instagram, Facebook, LinkedIn, TikTok, YouTube, X, Snapchat and WhatsApp links on each business website.</p>
      <p data-i18n="socials_p2">Website checks may slow the scrape compared with collecting Maps listings alone. Pages already fetched for emails are reused.</p>
      <p data-i18n="socials_p3">Turn this option off when you do not need social accounts.</p>
    </div>
    <div id="browser-help" class="info-note" popover role="note" aria-label="Website rendering speed" data-i18n-aria-label="render_note">
      <strong data-i18n="render_h">Render websites</strong>
      <p data-i18n="render_p1">Retries websites when the quick website check finds no email addresses or social profile links.</p>
      <p data-i18n="render_p2">This can slow the scrape. Browser retries share a 30-second budget per job, plus cleanup time. Leave this off for the fastest run.</p>
    </div>
  </fieldset>
  <div class="sections">
  <details><summary data-i18n="loc">Location and language</summary><div class="body">
    <p class="wide soft" data-i18n="loc_hint">Each job centres the map on its city.</p>
    <label for="zoom"><span data-i18n="zoom">Zoom</span><input id="zoom" type="number" min="1" max="21" value="15"></label>
    <label for="lang"><span data-i18n="glang">Google language</span><input id="lang" value="en" maxlength="2" pattern="[A-Za-z]{{2}}" dir="ltr"></label>
    <label for="country"><span><span data-i18n="country">Country</span> <span class="soft" data-i18n="optional">optional</span></span><input id="country" maxlength="2" pattern="[A-Za-z]{{2}}" dir="ltr" placeholder="the city's" data-i18n-placeholder="country_ph"></label>
  </div></details>
  <details><summary data-i18n="adv">Advanced options</summary><div class="body">
    <label for="depth"><span data-i18n="depth">Depth</span><input id="depth" type="number" min="1" max="1000" value="5">
      <span class="soft" data-i18n="depth_hint">About 20 places each.</span></label>
    <label for="max_time"><span data-i18n="max_time">Time limit, seconds</span><input id="max_time" type="number" min="1" max="86400" value="600"></label>
    <label for="reviews"><span data-i18n="reviews">Reviews per place</span><input id="reviews" type="number" min="0" max="5" value="0">
      <span class="soft" data-i18n="reviews_hint">0 to 5; about 2-4 s more per place.</span></label>
    <label class="chip wide"><input type="checkbox" id="verify"> <span data-i18n="verify">Check each email's domain (MX record) and drop the ones that do not exist</span></label>
  </div></details>
  <details><summary data-i18n="proxies">Proxies</summary><div class="body">
    <label class="wide" for="proxies"><span data-i18n="per_line">One per line</span>
      <textarea id="proxies" rows="3" autocomplete="off" dir="ltr" placeholder="e.g. http://user:pass@proxy.example.com:8000"></textarea>
      <span class="soft" data-i18n="proxies_hint">http:// or https://, with or without user:pass; socks5:// without a login. Searches take turns,
      and one Google refuses goes through the next. Passwords show as ***.</span></label>
  </div></details>
  </div>
  <div class="go"><button class="primary" id="go" data-i18n="start">Start scraping</button><p id="msg" role="status" aria-live="polite"></p></div>
  <label id="keybox" for="key" hidden><span data-i18n="api_key">API key (SCRAPER_API_KEY)</span><input id="key" type="password" autocomplete="off" dir="ltr"></label>
</form></section>
<section class="card glass" aria-labelledby="h-jobs"><h2 id="h-jobs" data-i18n="jobs">Jobs</h2>
<p class="lead soft" data-i18n="jobs_hint">Updates every few seconds. Downloads are named after the search.</p>
<div class="scroll"><table><thead><tr><th data-i18n="th_search">Search</th><th data-i18n="th_created">Created</th><th data-i18n="th_status">Status</th><th data-i18n="th_results">Results</th></tr></thead>
<tbody id="jobs"></tbody></table></div></section>
</main>
<script nonce="{nonce}">
const $ = id => document.getElementById(id);
const I18N = {i18n};  // engine/ui_text.py: the page's text in English and Arabic
let LANG = document.documentElement.lang === 'ar' ? 'ar' : 'en';
function t(k, ...v) {{  // the text for key k in the page's language, %1 %2 … filled in order
  const s = (I18N[LANG] || {{}})[k] ?? I18N.en[k] ?? k;
  return s.replace(/%(\\d)/g, (_, i) => String(v[i - 1] ?? ''));
}}
const LOCALE = () => LANG === 'ar' ? 'ar-SA-u-ca-gregory-nu-latn' : [];  // Gregorian dates, Western digits
function applyLang() {{  // every marked element as text (never parsed as HTML), and the page's direction
  const html = document.documentElement; html.lang = LANG; html.dir = LANG === 'ar' ? 'rtl' : 'ltr';
  document.querySelectorAll('[data-i18n]').forEach(el => {{ el.textContent = t(el.dataset.i18n); }});
  for (const a of ['placeholder', 'aria-label', 'title'])
    document.querySelectorAll('[data-i18n-' + a + ']').forEach(el => el.setAttribute(a, t(el.getAttribute('data-i18n-' + a))));
  document.title = t('title');
  const b = $('ui-lang'); b.textContent = t('lang_name'); b.lang = LANG === 'ar' ? 'en' : 'ar';
  tags($('whats'), whats); tags($('wheres'), wheres);
}}
$('ui-lang').addEventListener('click', () => {{
  LANG = LANG === 'ar' ? 'en' : 'ar';
  try {{ localStorage.setItem('gmskit-ui-lang', LANG); }} catch (e) {{}}
  applyLang(); load();
}});
let key = ''; try {{ key = localStorage.getItem('gmskit-key') || ''; }} catch (e) {{}}
$('key').value = key;
$('key').addEventListener('change', () => {{ key = $('key').value; try {{ localStorage.setItem('gmskit-key', key); }} catch (e) {{}} load(); }});
function api(method, path, body) {{
  const h = {{}}; if (key) h['X-API-Key'] = key; if (body) h['Content-Type'] = 'application/json';
  return fetch(path, {{method, headers: h, body: body ? JSON.stringify(body) : undefined}}).then(r => {{
    if (r.status === 401) {{ $('keybox').hidden = false; throw new Error(t('need_key')); }}
    return r;
  }});
}}
function say(text, kind) {{ $('msg').textContent = text; $('msg').className = kind || ''; }}
function cell(tr, text, cls) {{ const td = document.createElement('td'); td.textContent = text; if (cls) td.className = cls; tr.appendChild(td); return td; }}
function button(td, label, fn) {{ const b = document.createElement('button'); b.type = 'button'; b.textContent = label; b.addEventListener('click', fn); td.appendChild(b); }}
async function download(j, fmt) {{
  const r = await api('GET', '/api/v1/jobs/' + j.ID + '/download' + (fmt === 'csv' ? '' : '?format=' + fmt));
  if (!r.ok) return say(t('no_results'), 'bad');
  const a = document.createElement('a'); a.href = URL.createObjectURL(await r.blob());
  a.download = fileName(j) + (fmt === 'leads' ? '-leads.csv' : '.' + fmt); document.body.appendChild(a); a.click(); a.remove();
}}
function fileName(j) {{  // "bakery-in-portland-or-c063a815": after the search, plus the job id's start
  const s = (j.Name || '').normalize('NFKD').replace(/[\\u0300-\\u036f]/g, '').toLowerCase()
    .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60);
  return (s || 'results') + '-' + j.ID.slice(0, 8);
}}
function progress(j) {{  // [state word, the rest]: "working", "keyword 1 of 2 · 40 places"
  const p = j.Progress || {{}}, name = I18N.en['st_' + j.Status] ? t('st_' + j.Status) : j.Status;
  if (j.Status === 'pending') return [p.keywords_done ? name + ' (' + t('resumes', p.keywords_done + 1) + ')' : name, ''];
  if (j.Status !== 'working') return [name, p.places ? t('places', p.places) : ''];
  const stage = {{search: t('kw_of', Math.min(p.keywords_done + 1, p.keywords_total), p.keywords_total),
    reviews: t('reading_reviews') + (p.reviews_total ? ' ' + t('n_of', p.reviews_done, p.reviews_total) : ''),
    websites: t('checking_sites')}}[p.stage] || p.stage || '';
  return [name, stage + ' · ' + t('places', p.places || 0)];
}}
async function remove(j) {{
  if (!confirm(t('del_confirm'))) return;
  const r = await api('DELETE', '/api/v1/jobs/' + j.ID); say(r.ok ? t('deleted') : t('not_deleted'), r.ok ? 'ok' : 'bad'); load();
}}
async function load() {{
  try {{
    const list = await (await api('GET', '/api/v1/jobs')).json() || [];
    const tb = $('jobs'); tb.replaceChildren();
    for (const j of list) {{
      const tr = document.createElement('tr');
      const name = cell(tr, ''), label = document.createElement('bdi'); label.textContent = j.Name; name.appendChild(label);
      if (j.Error) {{ const s = document.createElement('div'); s.className = 'note'; s.dir = 'ltr'; s.textContent = j.Error; name.appendChild(s); }}
      const when = new Date(j.Date);  // shown in this computer's time zone
      cell(tr, isNaN(when) ? j.Date : when.toLocaleString(LOCALE(), {{dateStyle: 'medium', timeStyle: 'short'}}), 'when');
      const st = cell(tr, ''), s = document.createElement('div');
      const [word, more] = progress(j);
      s.className = 'state ' + j.Status; s.textContent = word; st.appendChild(s);
      if (more) {{ const c = document.createElement('div'); c.className = 'count'; c.textContent = more; st.appendChild(c); }}
      if (j.Status === 'working') {{
        const bar = document.createElement('progress'); bar.max = 100; bar.value = (j.Progress || {{}}).percent || 0;
        bar.setAttribute('aria-label', t('progress_of', j.Name)); st.appendChild(bar);
      }}
      const act = cell(tr, ''), row = document.createElement('div'); row.className = 'row'; act.appendChild(row);
      if (j.Status !== 'pending' || (j.Progress || {{}}).places) {{
        const v = document.createElement('a'); v.className = 'btn view'; v.href = '/results?id=' + encodeURIComponent(j.ID);
        v.textContent = t('view'); row.appendChild(v);
        button(row, t('leads_csv'), () => download(j, 'leads')); button(row, t('full_csv'), () => download(j, 'csv')); button(row, t('json'), () => download(j, 'json'));
      }}
      button(row, t('delete'), () => remove(j));
      tb.appendChild(tr);
    }}
    if (!list.length) {{ const tr = document.createElement('tr'); cell(tr, t('no_jobs'), 'soft').colSpan = 4; tb.appendChild(tr); }}
  }} catch (e) {{ say(e.message, 'bad'); }}
}}
const TYPES = {types};
const whats = [], wheres = [];  // picked business types, picked cities {{label, lat, lon, country}}
function tags(box, list) {{  // each pick is a button; pressing it removes the pick
  box.replaceChildren();
  list.forEach((v, i) => {{
    const b = document.createElement('button'), text = v.label || v; b.type = 'button'; b.className = 'tag'; b.dir = 'auto';
    b.textContent = text + ' ×'; b.setAttribute('aria-label', t('remove', text));
    b.addEventListener('click', () => {{ list.splice(i, 1); tags(box, list); }}); box.appendChild(b);
  }});
}}
function combo(input, box, source, choose) {{  // a box that takes only picks from its own list: arrows move, Enter or a click picks
  let items = [], active = -1, stale = false;
  function show(list) {{
    items = list; active = list.length ? 0 : -1; stale = false; box.replaceChildren();
    list.forEach((it, i) => {{
      const li = document.createElement('li'); li.id = box.id + '-' + i; li.setAttribute('role', 'option'); li.textContent = it.label;
      li.addEventListener('mousedown', ev => {{ ev.preventDefault(); pick(i); }}); box.appendChild(li);
    }});
    mark(); box.hidden = !list.length; input.setAttribute('aria-expanded', String(!box.hidden));
  }}
  function mark() {{
    [...box.children].forEach((li, i) => li.setAttribute('aria-selected', String(i === active)));
    if (active < 0) return input.removeAttribute('aria-activedescendant');
    input.setAttribute('aria-activedescendant', box.id + '-' + active); box.children[active].scrollIntoView({{block: 'nearest'}});
  }}
  function pick(i) {{ choose(items[i]); input.value = ''; say('', ''); source('', show); }}
  input.addEventListener('input', () => {{  // the list shown belongs to the old text until the source answers
    items = []; active = -1; stale = true; mark(); if ($('msg').className === 'bad') say('', ''); source(input.value.trim(), show); }});
  input.addEventListener('focus', () => source(input.value.trim(), show));
  input.addEventListener('blur', () => show([]));
  input.addEventListener('keydown', ev => {{
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {{
      ev.preventDefault(); if (!items.length) return;
      active = (active + (ev.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length; mark();
    }} else if (ev.key === 'Enter') {{  // never submits the form
      ev.preventDefault();
      if (active >= 0) pick(active);
      else if (input.value.trim() && !stale) say(t('not_in_list', input.value.trim()), 'bad');
    }} else if (ev.key === 'Escape') show([]);
  }});
}}
combo($('what'), $('what-opts'), (q, show) => {{  // names that start with q first, then the rest; 50 at most
  q = q.toLowerCase();
  const hit = TYPES.filter(t => t.toLowerCase().includes(q)), first = hit.filter(t => t.toLowerCase().startsWith(q));
  show(first.concat(hit.filter(t => !first.includes(t))).slice(0, 50).map(t => ({{label: t}})));
}}, t => {{ if (!whats.includes(t.label)) whats.push(t.label); tags($('whats'), whats); }});
(function () {{  // What also offers Google's own category names, cached for 30 days, as text only
  const key = 'gmskit-categories', month = 30 * 86400000, base = s => s.toLowerCase().replace(/s$/, '');
  function add(names) {{  // after the kit's own list; "Dentist" is dropped when "Dentists" is there
    const have = new Set(TYPES.map(base));
    for (const n of names) if (!have.has(base(n))) {{ have.add(base(n)); TYPES.push(n); }}
  }}
  try {{
    const c = JSON.parse(localStorage.getItem(key) || 'null');
    if (c && Date.now() - c.t < month && Array.isArray(c.names)) return add(c.names);
  }} catch (e) {{}}
  fetch('{categories}', {{credentials: 'omit'}}).then(r => r.ok ? r.text() : '').then(text => {{
    const names = text.split('\\n').map(s => s.trim()).filter(s => s && s.length <= 80).slice(0, 5000);
    if (!names.length) return;
    add(names);
    try {{ localStorage.setItem(key, JSON.stringify({{t: Date.now(), names}})); }} catch (e) {{}}
  }}).catch(() => {{}});
}})();
let timer = 0;
combo($('where'), $('where-opts'), (q, show) => {{  // the biggest cities that start with q; nothing typed, the biggest US ones
  clearTimeout(timer);
  timer = setTimeout(async () => {{
    try {{
      const r = await api('GET', '/api/v1/cities?q=' + encodeURIComponent(q)); if (!r.ok) return;
      const found = await r.json();
      if (q === $('where').value.trim() && document.activeElement === $('where')) show(found);  // else a newer lookup is coming
    }} catch (e) {{ say(e.message, 'bad'); }}
  }}, 120);
}}, c => {{ if (!wheres.some(w => w.label === c.label)) wheres.push(c); tags($('wheres'), wheres); }});
$('f').addEventListener('submit', async ev => {{
  ev.preventDefault();
  for (const box of [$('what'), $('where')]) if (box.value.trim()) {{ box.focus();
    return say(t('not_picked', box.value.trim()), 'bad'); }}
  if (!whats.length || !wheres.length) {{ (whats.length ? $('where') : $('what')).focus();
    return say(t('pick_both'), 'bad'); }}
  const proxies = $('proxies').value.split('\\n').map(s => s.trim()).filter(Boolean);
  const go = $('go'); go.disabled = true; go.textContent = t('starting');
  let started = 0;
  try {{
    for (const c of wheres) {{  // one job per city, its map centred on that city
      const keywords = whats.map(w => w + ' in ' + c.label);
      const body = {{name: Array.from(keywords[0] + (keywords.length > 1 ? ' +' + (keywords.length - 1) + ' more' : '')).slice(0, 200).join(''),
        keywords, lang: $('lang').value.trim().toLowerCase(), country: $('country').value.trim().toLowerCase() || c.country.toLowerCase(),
        lat: c.lat, lon: c.lon, zoom: +$('zoom').value || 15, depth: +$('depth').value, max_time: +$('max_time').value,
        email: $('email').checked, socials: $('socials').checked, browser_sites: $('browser-sites').checked, verify_emails: $('verify').checked,
        reviews_max: +$('reviews').value || 0}};
      if (proxies.length) body.proxies = proxies;
      const r = await api('POST', '/api/v1/jobs', body), d = await r.json();
      if (!r.ok) return say(started ? t('not_started_after', started, d.message) : t('not_started', d.message), 'bad');
      started++;
    }}
    say(started === 1 ? t('started_one') : t('started_many', started), 'ok');
  }} catch (e) {{ say(e.message, 'bad'); }}
  finally {{ go.disabled = false; go.textContent = t('start'); load(); }}
}});
applyLang(); load(); setInterval(load, 3000);
(function () {{  // update notice: GitHub's latest release once a day, shown only when it is newer than this copy
  const key = 'gmskit-update', day = 86400000, mine = '{version}';
  const num = v => (String(v).replace(/^v/, '').split('.').slice(0, 3).map(x => parseInt(x, 10) || 0));
  const newer = (a, b) => {{ const x = num(a), y = num(b); for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i] > y[i]; return false; }};
  function show(tag) {{
    if (!/^v?\\d+\\.\\d+\\.\\d+/.test(tag || '') || !newer(tag, mine)) return;
    $('up-v').textContent = String(tag).replace(/^v/, '').slice(0, 20);
    $('up-link').href = '{repo}/releases/tag/' + encodeURIComponent(tag);
    $('update').hidden = false;
  }}
  try {{
    const c = JSON.parse(localStorage.getItem(key) || 'null');
    if (c && Date.now() - c.t < day) return show(c.tag);
  }} catch (e) {{}}
  fetch('{releases}', {{cache: 'no-store', credentials: 'omit', headers: {{Accept: 'application/vnd.github+json'}}}})
    .then(r => r.ok ? r.json() : null).then(d => {{
      if (!d || typeof d.tag_name !== 'string') return;
      show(d.tag_name);
      try {{ localStorage.setItem(key, JSON.stringify({{t: Date.now(), tag: d.tag_name}})); }} catch (e) {{}}
    }}).catch(() => {{}});
}})();
(function () {{  // sponsor tiles: only the entries Mahan marks "ui": true in sponsors.json, as text, https links only
  const box = $('sponsors'), grid = $('sp-grid'), key = 'gmskit-sponsors', day = 86400000;
  $('sp-close').addEventListener('click', () => {{ box.hidden = true; }});  // as gosom: hidden until the page reloads
  const svg = (tag, attrs) => {{ const e = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const k in attrs) e.setAttribute(k, attrs[k]); return e; }};
  function render(list) {{
    const shown = Array.isArray(list) ? list.filter(s => s && s.ui === true && typeof s.name === 'string' && s.name.trim()
      && typeof s.url === 'string' && s.url.startsWith('https://')).slice(0, 4) : [];
    if (!shown.length) return;
    grid.replaceChildren();
    for (const s of shown) {{
      const a = document.createElement('a'), mark = document.createElement('span'), body = document.createElement('span');
      a.className = 'sp'; a.href = s.url; a.target = '_blank'; a.rel = 'noopener noreferrer sponsored'; a.dir = 'ltr';
      mark.className = 'sp-mark'; mark.setAttribute('aria-hidden', 'true'); mark.textContent = s.name.trim()[0].toUpperCase();
      if (/^#[0-9a-f]{{6}}$/i.test(s.color || '')) {{  // the sponsor's own colour, with ink or white for contrast
        const n = parseInt(s.color.slice(1), 16), lum = (0.299 * (n >> 16) + 0.587 * (n >> 8 & 255) + 0.114 * (n & 255)) / 255;
        mark.style.setProperty('--brand', s.color); mark.style.color = lum > .6 ? '#17191c' : '#fff';
      }}
      const b = document.createElement('b'); b.textContent = s.name.slice(0, 40);
      body.className = 'sp-body'; body.appendChild(b);
      if (typeof s.tagline === 'string' && s.tagline.trim()) {{
        const tl = s.tagline.trim().slice(0, 120), line = document.createElement('span');
        line.className = 'sp-line'; line.textContent = tl[0].toUpperCase() + tl.slice(1); body.appendChild(line);
      }}
      const go = svg('svg', {{width: 18, height: 18, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
        'stroke-width': 2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round', class: 'sp-go', 'aria-hidden': 'true'}});
      go.appendChild(svg('path', {{d: 'M7 17L17 7M8 7h9v9'}}));
      a.append(mark, body, go); grid.appendChild(a);
    }}
    grid.hidden = $('sp-head').hidden = false;
  }}
  try {{
    const c = JSON.parse(localStorage.getItem(key) || 'null');
    if (c && Date.now() - c.t < day) return render(c.list);
  }} catch (e) {{}}
  fetch('{sponsors}', {{cache: 'no-store', credentials: 'omit'}}).then(r => r.ok ? r.json() : null).then(d => {{
    if (!d || !Array.isArray(d.sponsors)) return;
    render(d.sponsors);
    try {{ localStorage.setItem(key, JSON.stringify({{t: Date.now(), list: d.sponsors}})); }} catch (e) {{}}
  }}).catch(() => {{}});
}})();
</script></body></html>"""
STYLE = re.search(r'<style nonce="\{nonce\}">(.*?)</style>', PAGE, re.S).group(1).replace("{{", "{").replace("}}", "}")

# /results?id=<job>: one job's rows in a table the user can search, filter and sort. The page fetches the rows from
# the API and sets every value as text; links only from http(s), tel:, mailto: and wa.me.
RESULTS = r"""<!doctype html>
<html lang="en" dir="ltr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light"><meta name="referrer" content="no-referrer">
<title>Results</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 24 24%27%3E%3Cpath fill=%27%230b7a5b%27 d=%27M12 2a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7zm0 9.5a2.5 2.5 0 1 1 0-5 2.5 2.5 0 0 1 0 5z%27/%3E%3C/svg%3E">
<script nonce="{nonce}">(function () {{  // the page's language and direction before it paints, as on the main page
  var l = ''; try {{ l = localStorage.getItem('gmskit-ui-lang') || ''; }} catch (e) {{}}
  if (l !== 'ar' && l !== 'en') l = String(navigator.language || '').toLowerCase().indexOf('ar') === 0 ? 'ar' : 'en';
  document.documentElement.lang = l; document.documentElement.dir = l === 'ar' ? 'rtl' : 'ltr';
}})();</script>
<style nonce="{nonce}">{style}</style>
<style nonce="{nonce}">
main {{ max-width: 1180px; }}
a.brand {{ text-decoration: none; color: inherit; }}
.jobname {{ display: block; margin: 0 0 6px; font: 600 1.05rem/1.45 var(--display); }}
.meta {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px 16px; }}
.meta .when {{ font-variant-numeric: tabular-nums; }}
.dl {{ margin-top: 16px; }}
.tools {{ display: flex; flex-wrap: wrap; align-items: end; gap: 12px 14px; }}
.tools .search {{ flex: 1 1 300px; }}
.sortbox {{ display: flex; align-items: center; gap: 10px; }}
select {{ font: inherit; min-height: 46px; padding: 8px 14px; color: var(--ink); cursor: pointer; border-radius: 14px;
  background: var(--field); border: 1px solid var(--line); box-shadow: inset 0 1px 2px rgb(16 24 40 / .06); }}
.only {{ margin-top: 14px; }}
.only .chip {{ min-height: 40px; padding: 6px 14px; font-size: .92rem; }}
#count {{ margin: 16px 0 6px; }} #count.bad {{ color: var(--bad); }}
@media (min-width: 601px) {{ table.results td {{ padding-top: 12px; padding-bottom: 12px; }} }}
@media (max-width: 600px) {{ table.results td:has(> .none:only-child) {{ display: none; }} table.results td + td {{ margin-top: 6px; }} }}
.place b {{ display: block; font: 650 1rem/1.4 var(--display); }}
.place .sub {{ display: block; color: var(--soft); font-size: .86rem; }}
.links {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
.links + .links {{ margin-top: 6px; }}
a.mini {{ display: inline-flex; align-items: center; gap: 6px; min-height: 32px; padding: 4px 11px; border-radius: 999px; color: var(--ink);
  font-size: .84rem; font-weight: 600; text-decoration: none; background: var(--glass-hi); border: 1px solid var(--line);
  box-shadow: inset 0 1px 0 var(--edge); max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
a.mini:hover {{ background: #fff; color: var(--ink); border-color: rgb(18 22 28 / .26); }}
a.mini.wa {{ color: #fff; background: #0d7a3f; border-color: #0a6533; }} a.mini.wa:hover {{ background: #0a6533; color: #fff; }}
a.mini.tel {{ font-variant-numeric: tabular-nums; }}
.rate {{ white-space: nowrap; font-variant-numeric: tabular-nums; }} .rate .star {{ color: #b77900; }} .rate .n {{ color: var(--soft); font-size: .86rem; }}
.none {{ color: var(--faint); }}
#empty {{ margin: 18px 0 0; }}
</style></head><body><main>
<header class="top glass"><a class="brand" href="/"><span class="mark" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 24 24"><path fill="currentColor" d="M12 2a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7zm0 9.5a2.5 2.5 0 1 1 0-5 2.5 2.5 0 0 1 0 5z"/></svg></span>
  <h1 data-i18n="title">Google Maps Scraper Kit</h1></a>
<nav><a class="pill" href="/" data-i18n="back">All jobs</a>
  <button type="button" class="lang-btn" id="ui-lang" lang="ar" aria-label="Switch the page to Arabic" data-i18n-aria-label="switch_lang">العربية</button></nav></header>
<section class="card glass" aria-labelledby="h-res"><h2 id="h-res" data-i18n="results">Results</h2>
  <bdi class="jobname" id="job-name"></bdi>
  <div class="meta soft"><span class="state" id="job-state"></span><span class="when" id="job-when"></span><span id="live" data-i18n="live" hidden>Still running: refreshes every few seconds.</span></div>
  <div class="row dl" id="dl" hidden></div>
</section>
<section class="card glass" aria-label="Results" data-i18n-aria-label="results">
  <div class="tools">
    <div class="search"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
      stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg>
      <input id="q" type="search" autocomplete="off" placeholder="Search names, categories, addresses and phones"
        data-i18n-placeholder="filter_ph" aria-label="Search the results" data-i18n-aria-label="filter_ph"></div>
    <label class="sortbox" for="sort"><span data-i18n="sort">Sort</span><select id="sort">
      <option value="" data-i18n="sort_found">As found</option><option value="reviews" data-i18n="sort_reviews">Most reviews</option>
      <option value="rating" data-i18n="sort_rating">Highest rating</option><option value="name" data-i18n="sort_name">Name</option></select></label>
  </div>
  <fieldset class="collect only"><legend data-i18n="only">Only with</legend>
    <label class="chip"><input type="checkbox" value="phone"> <span data-i18n="f_phone">Phone</span></label>
    <label class="chip"><input type="checkbox" value="whatsapp"> <span data-i18n="f_whatsapp">WhatsApp</span></label>
    <label class="chip"><input type="checkbox" value="website"> <span data-i18n="f_website">Website</span></label>
    <label class="chip"><input type="checkbox" value="email"> <span data-i18n="f_email">Email</span></label>
    <label class="chip"><input type="checkbox" value="social"> <span data-i18n="f_social">Social accounts</span></label>
  </fieldset>
  <p id="count" role="status" aria-live="polite" data-i18n="loading">Loading results…</p>
  <div class="scroll"><table class="results"><thead><tr><th data-i18n="col_place">Place</th><th data-i18n="col_phone">Phone</th>
    <th data-i18n="col_contact">Website and email</th><th data-i18n="col_rating">Rating</th><th data-i18n="col_social">Social</th></tr></thead>
    <tbody id="rows"></tbody></table></div>
  <p id="empty" class="soft" hidden></p>
  <div class="go"><button type="button" id="more" hidden></button></div>
</section>
</main>
<script nonce="{nonce}">
const $ = id => document.getElementById(id);
const I18N = {i18n};  // engine/ui_text.py
let LANG = document.documentElement.lang === 'ar' ? 'ar' : 'en';
function t(k, ...v) {{
  const s = (I18N[LANG] || {{}})[k] ?? I18N.en[k] ?? k;
  return s.replace(/%(\d)/g, (_, i) => String(v[i - 1] ?? ''));
}}
const LOCALE = () => LANG === 'ar' ? 'ar-SA-u-ca-gregory-nu-latn' : [];
const ID = new URLSearchParams(location.search).get('id') || '';
let key = ''; try {{ key = localStorage.getItem('gmskit-key') || ''; }} catch (e) {{}}
let JOB = null, ROWS = [], LIMIT = 200, timer = 0, failed = null;  // failed: [message key, or raw text]
function api(path) {{ const h = {{}}; if (key) h['X-API-Key'] = key; return fetch(path, {{headers: h}}); }}

// Every value below is third-party text from Google Maps and business websites. It is only ever set as
// text (textContent), and a link is made only from a checked scheme: http(s), tel:, mailto: or wa.me.
const DIGITS = s => String(s || '').replace(/[٠-٩]/g, d => d.charCodeAt(0) - 0x660).replace(/[۰-۹]/g, d => d.charCodeAt(0) - 0x6f0);
function web(u) {{ try {{ const x = new URL(String(u || '').trim()); return x.protocol === 'https:' || x.protocol === 'http:' ? x.href : ''; }} catch (e) {{ return ''; }} }}
function tel(p) {{ const d = DIGITS(p).replace(/[^\d+]/g, ''); return d.replace(/\D/g, '').length >= 6 ? 'tel:' + d : ''; }}
function wa(r) {{  // the website's own WhatsApp link, else a Saudi mobile number (05…, 5…, +9665…) as a wa.me chat
  const own = web(r.whatsapp); if (/^https:\/\/(wa\.me|api\.whatsapp\.com|chat\.whatsapp\.com)\//.test(own)) return own;
  let d = DIGITS(r.phone).replace(/\D/g, '');
  if (/^05\d{{8}}$/.test(d)) d = '966' + d.slice(1); else if (/^5\d{{8}}$/.test(d)) d = '966' + d; else if (/^009665\d{{8}}$/.test(d)) d = d.slice(2);
  return /^9665\d{{8}}$/.test(d) ? 'https://wa.me/' + d : '';
}}
function mails(r) {{ return String(r.emails || '').split(/[,;\s]+/).filter(e => /^[^\s@<>"'()]+@[^\s@<>"'()]+\.[a-z]{{2,}}$/i.test(e)); }}
const SOCIAL = [['instagram', 'Instagram'], ['snapchat', 'Snapchat'], ['tiktok', 'TikTok'], ['x', 'X'], ['facebook', 'Facebook'],
  ['linkedin', 'LinkedIn'], ['youtube', 'YouTube']];
const socials = r => SOCIAL.filter(([k]) => web(r[k]));
const num = v => parseFloat(String(v || '').replace(',', '.')) || 0;
const HAS = {{phone: r => !!tel(r.phone), whatsapp: r => !!wa(r), website: r => !!web(r.website), email: r => mails(r).length > 0,
  social: r => socials(r).length > 0}};

function link(box, href, text, cls, label) {{
  const a = document.createElement('a'); a.href = href; a.textContent = text; a.className = 'mini' + (cls ? ' ' + cls : '');
  if (/^https?:/.test(href)) {{ a.target = '_blank'; a.rel = 'noopener noreferrer nofollow'; }}
  if (label) a.setAttribute('aria-label', label); a.dir = 'ltr'; box.appendChild(a); return a;
}}
function td(tr, cls) {{ const c = document.createElement('td'); if (cls) c.className = cls; tr.appendChild(c); return c; }}
function line(parent, cls) {{ const d = document.createElement('div'); d.className = cls; parent.appendChild(d); return d; }}
function dash(c) {{ const s = document.createElement('span'); s.className = 'none'; s.textContent = '—'; c.appendChild(s); }}
function row(r) {{
  const tr = document.createElement('tr');
  const place = td(tr, 'place'), b = document.createElement('b'), name = document.createElement('bdi');
  name.textContent = r.title || '—'; b.appendChild(name); place.appendChild(b);
  for (const k of ['category', 'address']) if (r[k]) {{  // the line follows the page; the text keeps its own direction
    const s = document.createElement('bdi'); s.textContent = r[k]; line(place, 'sub').appendChild(s); }}
  const map = web(r.link); if (/^https:\/\/(www\.|maps\.)?google\.[a-z.]+\//.test(map)) link(line(place, 'links'), map, t('map'));
  const ph = td(tr), p = tel(r.phone), w = wa(r);
  if (p || w) {{ const box = line(ph, 'links'); if (p) link(box, p, r.phone, 'tel'); if (w) link(box, w, t('f_whatsapp'), 'wa'); }} else dash(ph);
  const ct = td(tr), site = web(r.website), em = mails(r);
  if (site) link(line(ct, 'links'), site, new URL(site).hostname.replace(/^www\./, ''));
  if (em.length) {{ const box = line(ct, 'links'); em.slice(0, 3).forEach(e => link(box, 'mailto:' + e, e)); }}
  if (!site && !em.length) dash(ct);
  const rt = td(tr, 'rate');
  if (num(r.review_rating)) {{
    const s = document.createElement('span'); s.className = 'star'; s.textContent = '★ '; rt.append(s, num(r.review_rating).toFixed(1));
    if (num(r.review_count)) {{ const n = document.createElement('span'); n.className = 'n'; n.textContent = ' (' + Math.round(num(r.review_count)).toLocaleString(LOCALE()) + ')'; rt.appendChild(n); }}
  }} else dash(rt);
  const so = td(tr), list = socials(r);
  if (list.length) {{ const box = line(so, 'links'); for (const [k, label] of list) link(box, web(r[k]), label); }} else dash(so);
  return tr;
}}
function render() {{
  if (failed || !JOB) return;
  const q = $('q').value.trim().toLowerCase(), need = [...document.querySelectorAll('.only input:checked')].map(i => i.value);
  let list = ROWS.filter(r => (!q || [r.title, r.category, r.address, r.phone, r.emails].join(' ').toLowerCase().includes(q))
    && need.every(n => HAS[n](r)));
  const by = $('sort').value;
  if (by === 'reviews') list = list.slice().sort((a, b) => num(b.review_count) - num(a.review_count) || num(b.review_rating) - num(a.review_rating));
  if (by === 'rating') list = list.slice().sort((a, b) => num(b.review_rating) - num(a.review_rating) || num(b.review_count) - num(a.review_count));
  if (by === 'name') list = list.slice().sort((a, b) => String(a.title || '').localeCompare(String(b.title || ''), LANG));
  const c = $('count'); c.className = 'soft'; c.textContent = t('showing', list.length, ROWS.length);
  $('rows').replaceChildren(...list.slice(0, LIMIT).map(row));
  $('more').hidden = list.length <= LIMIT; $('more').textContent = t('show_more', Math.min(200, list.length - LIMIT));
  $('empty').hidden = list.length > 0; $('empty').textContent = ROWS.length ? t('no_match') : t('no_rows_yet');
}}
function fail(k, raw) {{ failed = [k, raw]; const c = $('count'); c.textContent = raw || t(k); c.className = 'bad'; $('rows').replaceChildren(); }}
function fileName(j) {{
  const s = (j.Name || '').normalize('NFKD').replace(/[̀-ͯ]/g, '').toLowerCase()
    .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60);
  return (s || 'results') + '-' + j.ID.slice(0, 8);
}}
async function download(fmt) {{
  const r = await api('/api/v1/jobs/' + JOB.ID + '/download' + (fmt === 'csv' ? '' : '?format=' + fmt));
  if (!r.ok) return fail('no_results');
  const a = document.createElement('a'); a.href = URL.createObjectURL(await r.blob());
  a.download = fileName(JOB) + (fmt === 'leads' ? '-leads.csv' : '.' + fmt); document.body.appendChild(a); a.click(); a.remove();
}}
function head() {{
  if (!JOB) return;
  $('job-name').textContent = JOB.Name || ''; document.title = t('results') + ' · ' + (JOB.Name || '');
  const st = $('job-state'); st.className = 'state ' + JOB.Status; st.textContent = I18N.en['st_' + JOB.Status] ? t('st_' + JOB.Status) : JOB.Status;
  const when = new Date(JOB.Date); $('job-when').textContent = isNaN(when) ? '' : when.toLocaleString(LOCALE(), {{dateStyle: 'medium', timeStyle: 'short'}});
  $('live').hidden = !(JOB.Status === 'working' || JOB.Status === 'pending');
  const dl = $('dl'); dl.replaceChildren();
  for (const [k, fmt] of [['leads_csv', 'leads'], ['full_csv', 'csv'], ['json', 'json']]) {{
    const b = document.createElement('button'); b.type = 'button'; b.textContent = t(k); b.addEventListener('click', () => download(fmt)); dl.appendChild(b);
  }}
  dl.hidden = !ROWS.length;
}}
async function load() {{
  clearTimeout(timer);
  if (!/^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}$/.test(ID)) return fail('job_missing');
  try {{
    const jr = await api('/api/v1/jobs/' + ID);
    if (jr.status === 401) return fail('need_key');
    if (!jr.ok) return fail('job_missing');
    JOB = await jr.json();
    const r = await api('/api/v1/jobs/' + ID + '/download?format=json');
    ROWS = r.ok ? (await r.json()) || [] : [];
    if (!Array.isArray(ROWS)) ROWS = [];
    head(); render();
    if (JOB.Status === 'working' || JOB.Status === 'pending') timer = setTimeout(load, 5000);
  }} catch (e) {{ fail('', e.message); }}
}}
function applyLang() {{
  const html = document.documentElement; html.lang = LANG; html.dir = LANG === 'ar' ? 'rtl' : 'ltr';
  document.querySelectorAll('[data-i18n]').forEach(el => {{ el.textContent = t(el.dataset.i18n); }});
  for (const a of ['placeholder', 'aria-label', 'title'])
    document.querySelectorAll('[data-i18n-' + a + ']').forEach(el => el.setAttribute(a, t(el.getAttribute('data-i18n-' + a))));
  document.title = t('results');
  const b = $('ui-lang'); b.textContent = t('lang_name'); b.lang = LANG === 'ar' ? 'en' : 'ar';
  if (failed) fail(...failed);
  head(); render();
}}
$('ui-lang').addEventListener('click', () => {{
  LANG = LANG === 'ar' ? 'en' : 'ar';
  try {{ localStorage.setItem('gmskit-ui-lang', LANG); }} catch (e) {{}}
  applyLang();
}});
$('q').addEventListener('input', () => {{ LIMIT = 200; render(); }});
$('sort').addEventListener('change', () => {{ LIMIT = 200; render(); }});
document.querySelectorAll('.only input').forEach(i => i.addEventListener('change', () => {{ LIMIT = 200; render(); }}));
$('more').addEventListener('click', () => {{ LIMIT += 200; render(); }});
applyLang(); load();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "gmskit-engine"
    sys_version = ""
    timeout = 30  # a client that stalls mid-body or idles on keep-alive would otherwise pin a thread for good

    def log_message(self, fmt, *args):  # errors are logged by reply(); polls would flood the log
        pass

    def reply(self, code, body=b"", ctype="application/json", headers=()):
        if ctype == "application/json":
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Engine", MARK)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        if self.close_connection:  # tell the client too, so it never reuses the socket
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        if code >= 400:
            log(f"{self.command} {self.path.split('?')[0]!r} -> {code}")  # repr: no control characters in the log

    def fail(self, code, message):
        if self.command != "GET":  # a refused POST or DELETE may leave its body unread on the socket
            self.close_connection = True
        self.reply(code, {"code": code, "message": message})

    def guard(self):
        """Host (DNS rebinding) and Origin (cross-site posts) checks, plus the optional key."""
        host = self.headers.get("Host", "")
        if not HOST_OK.match(host):
            self.close_connection = True
            self.fail(421, "this engine answers to localhost only")
            return False
        origin = self.headers.get("Origin")  # only this page: a dev server on another local port is another site
        if origin is not None and not (ORIGIN_OK.match(origin) and origin.split("://", 1)[1].lower() == host.lower()):
            self.close_connection = True
            self.fail(403, "requests from other websites are refused")
            return False
        key, path = self.server.api_key, self.path.split("?")[0]
        if key and path not in ("/", "/api/docs", "/api/openapi.json") and not hmac.compare_digest(
                self.headers.get("X-API-Key", "").encode("latin-1", "replace"), key.encode()):  # headers arrive as latin-1
            self.fail(401, "missing or wrong X-API-Key")
            return False
        return True

    def body(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            self.close_connection = True
            self.fail(411, "send a Content-Length")
            return _REPLIED
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 <= n <= MAX_BODY:
            self.close_connection = True
            self.fail(413 if n > MAX_BODY else 400, "the body must be 1 MB or less")
            return _REPLIED
        try:
            return json.loads(self.rfile.read(n) or b"null")
        except (ValueError, RecursionError):  # bad JSON, bad UTF-8, or nested too deep to parse
            self.fail(400, "the body is not valid JSON")
            return _REPLIED

    def download(self, jid, query=""):
        data = self.server.store.read_csv(jid) if JOB_ID.match(jid or "") else None
        name = file_name(self.server.store.get(jid) if data is not None else None, jid or "")
        if data is None:
            return self.fail(404, "no results for this job (yet)")
        fmt = urllib.parse.parse_qs(query).get("format", ["csv"])[0]
        if fmt == "json":  # the same rows, every value a string, as in the CSV
            rows = list(csv.DictReader(io.StringIO(data.decode("utf-8", "replace"))))
            return self.reply(200, json.dumps(rows, ensure_ascii=False).encode(), "application/json; charset=utf-8",
                              [("Content-Disposition", f'attachment; filename="{name}.json"')])
        if fmt == "leads":
            return self.reply(200, jobs.leads_csv(data), "text/csv; charset=utf-8",
                              [("Content-Disposition", f'attachment; filename="{name}-leads.csv"')])
        if fmt != "csv":
            return self.fail(400, "format must be csv, leads or json")
        self.reply(200, jobs.guard_csv(data), "text/csv; charset=utf-8",  # a spreadsheet opens it: no formulas
                   [("Content-Disposition", f'attachment; filename="{name}.csv"')])

    def do_GET(self):
        if not self.guard():
            return
        path, _, query = self.path.partition("?")
        store = self.server.store
        if path == "/api/v1/jobs":  # null when empty, as before: the docs' health check
            return self.reply(200, [jobs.public(j) for j in store.all()] or None)
        m = JOB_PATH.match(path)
        if m:
            if m.group(2):
                return self.download(m.group(1), query)
            job = store.get(m.group(1))
            return self.reply(200, jobs.public(job)) if job else self.fail(404, "job not found")
        if path == "/download":  # the old web UI's download link
            return self.download(urllib.parse.parse_qs(query).get("id", [""])[0], query)
        if path == "/api/docs":
            nonce = secrets.token_urlsafe(16)
            csp = f"default-src 'none'; style-src 'nonce-{nonce}'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            return self.reply(200, docs_page(nonce).encode(), "text/html; charset=utf-8",
                              [("Content-Security-Policy", csp)])
        if path == "/api/v1/cities":
            return self.reply(200, find_cities(urllib.parse.parse_qs(query).get("q", [""])[0][:100]))
        if path == "/api/openapi.json":
            return self.reply(200, OPENAPI)
        if path == "/results":
            nonce = secrets.token_urlsafe(16)
            csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
                   "img-src 'self' data:; form-action 'none'; base-uri 'none'; frame-ancestors 'none'")
            page = RESULTS.format(nonce=nonce, style=STYLE, i18n=I18N_JS).encode()
            return self.reply(200, page, "text/html; charset=utf-8", [("Content-Security-Policy", csp)])
        if path == "/":
            nonce = secrets.token_urlsafe(16)
            csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                   "connect-src 'self' https://raw.githubusercontent.com https://api.github.com; img-src 'self' data:; "
                   "form-action 'self'; base-uri 'none'; "
                   "frame-ancestors 'none'")
            page = PAGE.format(nonce=nonce, version=VERSION, repo=REPO, sponsors=SPONSORS, releases=RELEASES, types=TYPES_JS,
                               categories=CATEGORIES, i18n=I18N_JS).encode()
            return self.reply(200, page, "text/html; charset=utf-8", [("Content-Security-Policy", csp)])
        self.fail(404, "not found")

    do_HEAD = do_GET  # the same headers (X-Engine included), no body

    def do_POST(self):
        if not self.guard():
            return
        if self.path.split("?")[0] != "/api/v1/jobs":
            return self.fail(404, "not found")
        body = self.body()
        if body is _REPLIED:
            return
        try:
            name, data = jobs.validate(body)
        except ValueError as e:
            return self.fail(422, str(e))
        try:
            jid = self.server.store.create(name, data)
        except (UnicodeEncodeError, ValueError) as e:  # validate() keeps these out; a belt for the braces
            return self.fail(422, f"invalid body: {e}")
        except sqlite3.Error as e:  # a full disk or a locked database: answer, do not drop the connection
            return self.fail(500, f"could not store the job: {e}")
        self.server.worker.wake.set()
        log(f"job {jid} created: {len(data['keywords'])} keyword(s)")
        self.reply(201, {"id": jid})

    def do_DELETE(self):
        if not self.guard():
            return
        m = JOB_PATH.match(self.path.split("?")[0])
        if not m or m.group(2):
            return self.fail(404, "not found")
        if not self.server.store.delete(m.group(1)):  # delete first: a job claimed after the cancel sees it is gone
            return self.fail(404, "job not found")
        self.server.worker.cancel(m.group(1))
        log(f"job {m.group(1)} deleted")
        self.reply(200, {"message": "deleted"})


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # on Windows SO_REUSEADDR would let a second server share the port
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind also calls socket.getfqdn(), a reverse DNS lookup that took over
        # 30 s on a macOS runner before the engine could answer. The name is never used here.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


def port_taken(port):
    """True if something answers on 127.0.0.1:port. With SO_REUSEADDR, macOS lets a new server bind
    127.0.0.1:port while another listens on *:port (the Docker engine), and takes its traffic."""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


class Server6(Server):
    address_family = socket.AF_INET6


def lock_data(folder):
    """An exclusive lock on <folder>/engine.lock, held for the engine's life: a second engine on the same
    data (serve.py --port N by hand) would flip the first one's job to pending and cut its CSV."""
    os.makedirs(folder, exist_ok=True)
    f = open(os.path.join(folder, "engine.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise OSError("its engine.lock is held")
    return f


def in_container():
    """True inside a Docker or Podman container (each leaves its marker file at the root)."""
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def make_servers(port, store, worker, api_key="", host="127.0.0.1"):
    """The server on host:port. On 127.0.0.1 also one on [::1]:port when this machine has IPv6
    loopback (Windows tries ::1 first for "localhost" and waits ~2 s before falling back)."""
    if port and port_taken(port):
        raise OSError(f"something already listens on port {port}")
    servers = [Server((host, port), Handler)]
    if host == "127.0.0.1":
        try:
            servers.append(Server6(("::1", servers[0].server_address[1]), Handler))
        except OSError:
            pass
    for s in servers:
        s.store, s.worker, s.api_key = store, worker, api_key
    return servers


def main():
    ap = argparse.ArgumentParser(description="The kit's Google Maps engine (local HTTP API and web UI).")
    ap.add_argument("--port", type=int, help="default: SCRAPER_PORT from the environment or .env, else 8080")
    ap.add_argument("--data", default=os.path.join(browser.HOME, "data"), help="jobs and results folder")
    ap.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "0.0.0.0"),
                    help="0.0.0.0 is for the Docker image only, where Docker publishes the port on the "
                         "host's 127.0.0.1 (default: 127.0.0.1)")
    a = ap.parse_args()
    if a.host != "127.0.0.1" and not in_container():
        # On a laptop or server 0.0.0.0 opens the engine to the network: the Host check stops DNS
        # rebinding from a browser, not a machine that sends "Host: localhost" itself.
        sys.exit("✗ --host 0.0.0.0 is for the Docker image only. On this machine the engine listens on "
                 "127.0.0.1, which keeps other machines out.")
    env = read_env()
    try:
        port = a.port or int(env["SCRAPER_PORT"] or 8080)
    except ValueError:
        sys.exit(f"✗ SCRAPER_PORT is not a number: {env['SCRAPER_PORT']!r}")
    browser.make_home()
    browser.sweep_profiles()
    try:
        hold = lock_data(a.data)  # noqa: F841 - held for the engine's life
    except OSError as e:
        sys.exit(f"✗ Another engine already uses {a.data}: {e}. Stop it first (python3 scripts/engine.py stop, "
                 "or docker compose stop).")
    store = jobs.Store(a.data)
    headless = env["SCRAPER_HEADLESS"].strip().lower() not in ("0", "false", "no", "off")
    worker = jobs.Worker(store, log, headless=headless)
    try:
        servers = make_servers(port, store, worker, env["SCRAPER_API_KEY"], a.host)
    except OSError as e:
        sys.exit(f"✗ Cannot listen on {a.host}:{port}: {e}")
    # Only now: an engine that cannot bind (another one runs on this data) must not touch its jobs.
    resumed, failed = store.recover()
    if resumed:
        log(f"{resumed} job(s) were still working when the engine last stopped: they resume from their last "
            "finished keyword")
    if failed:
        log(f"{failed} job(s) stopped mid-run {jobs.MAX_RESUMES + 1} times: marked failed, rows kept")
    try:
        imported = store.import_kit1(os.path.join(browser.HOME, "kit1"), log)
    except Exception as e:  # the old jobs never stop the engine from starting
        imported = 0
        log(f"kit 1.x jobs not imported, tried again on the next start: {type(e).__name__}: {e}")
    if imported:
        log(f"{imported} job(s) from kit 1.x imported with their results")
    worker.start()
    chrome = browser.find_chrome()
    where = f"http://localhost:{port}" if a.host == "127.0.0.1" else \
        f"{a.host}:{port} in this container, published on the host's 127.0.0.1"
    log(f"engine {VERSION} on {where} (browser: {chrome or 'none found'}{'' if headless else ', as a window'}"
        f"{', API key required' if env['SCRAPER_API_KEY'] else ''})")
    if not headless and browser.always_headless(chrome):
        log("SCRAPER_HEADLESS=0 is set, but the only browser is the downloaded headless shell, which cannot "
            "open a window: install Google Chrome (or Chromium, Edge, Brave) for window mode")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if hasattr(signal, "SIGBREAK"):  # Windows: scripts/engine.py stop sends Ctrl-Break to the engine's group
        signal.signal(signal.SIGBREAK, lambda *_: sys.exit(0))
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    code = 0
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception as e:  # noqa: BLE001
        log(f"engine crashed: {type(e).__name__}: {e}")
        code = 1
    finally:
        worker.shutdown(wait=8)  # the job in progress saves its place and resumes on the next start
        log("engine stopped")
        # Website-pass threads may still be inside a fetch (up to SITE_HARD s each); the interpreter
        # would wait for them before closing the socket. The job is already saved: leave now.
        os._exit(code)


if __name__ == "__main__":
    main()

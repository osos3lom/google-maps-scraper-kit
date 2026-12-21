"""Offline checks for .github/actions_scrape.py, the scrape.yml input checker. No network, no Chrome."""
import importlib.util, os, sys

spec = importlib.util.spec_from_file_location("actions_scrape", os.path.join(os.path.dirname(__file__), "actions_scrape.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
OUT = ["--out", os.path.join("out", "leads.csv")]


def bad(env, text):
    try:
        m.build(env)
    except m.InputError as e:
        assert text in str(e), (text, str(e))
        return
    raise AssertionError(f"accepted {env}")


assert m.build({"INPUT_KEYWORD": " dentists in Riyadh "}) == ["dentists in Riyadh"] + OUT
assert m.build({
    "INPUT_KEYWORD": "real estate agencies in Jeddah", "INPUT_CITY": "Jeddah, Saudi Arabia",
    "INPUT_COUNTRY": "SA", "INPUT_LANG": "en", "INPUT_DEPTH": "5",
    "INPUT_EXTRA_KEYWORDS": "مكاتب عقار جدة; property managers in Jeddah\n",
    "INPUT_OPTIONS": "--mobile-only --outreach --min-rating 4.5 --grid 3",
    "INPUT_WHATSAPP_TEXT": "Hello {name}", "SCRAPER_PROXIES": "http://a:b@h:1\nsocks5://h:2",
}) == ["real estate agencies in Jeddah", "--keyword", "مكاتب عقار جدة", "--keyword", "property managers in Jeddah",
       "--city", "Jeddah, Saudi Arabia", "--country", "sa", "--lang", "en", "--depth", "5",
       "--whatsapp-text", "Hello {name}", "--mobile-only", "--outreach", "--min-rating", "4.5", "--grid", "3",
       "--proxy", "http://a:b@h:1", "--proxy", "socks5://h:2"] + OUT
# a value that looks like a flag stays one argument: no shell ever sees it
assert m.build({"INPUT_KEYWORD": "--exclude x; rm -rf /"})[0] == "--exclude x; rm -rf /"

bad({}, "keyword is required")
bad({"INPUT_KEYWORD": "x", "INPUT_COUNTRY": "sau"}, "country")
bad({"INPUT_KEYWORD": "x", "INPUT_LANG": "e;"}, "lang")
bad({"INPUT_KEYWORD": "x", "INPUT_DEPTH": "50"}, "depth")
bad({"INPUT_KEYWORD": "x", "INPUT_OPTIONS": "--exclude /etc/passwd"}, "not allowed")
bad({"INPUT_KEYWORD": "x", "INPUT_OPTIONS": "--out /tmp/x.csv"}, "not allowed")
bad({"INPUT_KEYWORD": "x", "INPUT_OPTIONS": "--grid 30"}, "--grid needs")
bad({"INPUT_KEYWORD": "x", "INPUT_OPTIONS": "--min-rating"}, "--min-rating needs")
bad({"INPUT_KEYWORD": "x", "INPUT_OPTIONS": "--limit $(id)"}, "--limit needs")
print("actions_scrape: all checks passed")

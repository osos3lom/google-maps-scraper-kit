"""scrape.yml: turn the workflow's inputs (read from the environment, never pasted into a shell line) into
one scripts/scrape.py run, and run it. The options input takes only the flags in OPTIONS, so a run from the
browser cannot pass --exclude, --out or anything that reads or writes another file. Prints counts only:
scrape.py prints no scraped value. Exit status is scrape.py's.

  python .github/actions_scrape.py            run it
  python .github/actions_scrape.py --dry-run  print the scrape.py command line and stop
"""
import os, re, shlex, subprocess, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# flag -> None for a switch, or a pattern its value must match
OPTIONS = {
    "--mobile-only": None, "--has-phone": None, "--no-website": None, "--has-email": None,
    "--outreach": None, "--arabic-names": None, "--no-email": None, "--no-deep-emails": None,
    "--no-socials": None, "--tech": None, "--verify-emails": None, "--full": None,
    "--whatsapp": None, "--no-whatsapp": None, "--deep-scan": None,
    "--min-rating": r"[0-5](\.[0-9])?", "--min-reviews": r"[0-9]{1,6}", "--limit": r"[0-9]{1,6}",
    "--grid": r"([1-9]|10)", "--reviews": r"[1-5]", "--max-time": r"[0-9]{2,5}",
}
CODE = re.compile(r"[a-z]{2}")


class InputError(ValueError):
    pass


def build(env):
    """scrape.py's argument list from the INPUT_* variables, or InputError naming the bad input."""
    keyword = env.get("INPUT_KEYWORD", "").strip()
    if not keyword:
        raise InputError("keyword is required")
    args = [keyword]
    for extra in re.split(r"[\n;]", env.get("INPUT_EXTRA_KEYWORDS", "")):
        if extra.strip():
            args += ["--keyword", extra.strip()]
    city = env.get("INPUT_CITY", "").strip()
    if city:
        args += ["--city", city]
    for name in ("country", "lang"):
        value = env.get(f"INPUT_{name.upper()}", "").strip().lower()
        if value:
            if not CODE.fullmatch(value):
                raise InputError(f"{name} must be 2 letters, e.g. sa or en")
            args += [f"--{name}", value]
    depth = env.get("INPUT_DEPTH", "").strip()
    if depth:
        if not re.fullmatch(r"([1-9]|10)", depth):
            raise InputError("depth must be 1 to 10")
        args += ["--depth", depth]
    text = env.get("INPUT_WHATSAPP_TEXT", "").strip()
    if text:
        args += ["--whatsapp-text", text]
    words = shlex.split(env.get("INPUT_OPTIONS", ""))
    i = 0
    while i < len(words):
        flag = words[i]
        if flag not in OPTIONS:
            raise InputError(f"option {flag!r} is not allowed here; allowed: {' '.join(sorted(OPTIONS))}")
        pattern = OPTIONS[flag]
        if pattern is None:
            args.append(flag)
            i += 1
            continue
        if i + 1 >= len(words) or not re.fullmatch(pattern, words[i + 1]):
            raise InputError(f"option {flag} needs a value like {pattern}")
        args += [flag, words[i + 1]]
        i += 2
    for proxy in env.get("SCRAPER_PROXIES", "").split():
        args += ["--proxy", proxy]
    return args + ["--out", os.path.join("out", "leads.csv")]


def main():
    try:
        args = build(os.environ)
    except InputError as e:
        print(f"::error::{e}")  # an annotation on the run page
        return 2
    if "--dry-run" in sys.argv:
        shown = ["<proxy>" if prev == "--proxy" else a for prev, a in zip([""] + args, args)]
        print(shlex.join(["scrape.py"] + shown))
        return 0
    os.makedirs(os.path.join(ROOT, "out"), exist_ok=True)
    return subprocess.call([sys.executable, os.path.join(ROOT, "scripts", "scrape.py")] + args, cwd=ROOT)


if __name__ == "__main__":
    sys.exit(main())

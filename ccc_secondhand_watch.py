#!/usr/bin/env python3
"""
Watch the 40C3 second-hand ticket page and push a notification via ntfy
whenever its visible content changes.

Standard library only - no pip install needed (Python 3.8+).

Examples:
    # simplest: notify on any change, check every 60 s
    ./ccc_secondhand_watch.py --topic my-secret-40c3-topic

    # only alert when the "no tickets" message disappears
    ./ccc_secondhand_watch.py --topic my-topic --empty-text "no tickets"

    # self-hosted ntfy with access token
    ./ccc_secondhand_watch.py --server https://ntfy.example.org --topic t --token tk_xxx

Subscribe to the same topic in the ntfy app (Android/iOS/web) to get the pushes.
Pick a hard-to-guess topic name: anyone who knows it can read it on ntfy.sh.
"""

import argparse
import difflib
import hashlib
import html
import json
import random
import re
import sys
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

DEFAULT_URL = "https://tickets.events.ccc.de/40c3/secondhand/"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) 40c3-secondhand-watch/1.0 (personal ntfy notifier)"


# ---------------------------------------------------------------- page parsing

class TextExtractor(HTMLParser):
    """Collect visible text lines, skipping script/style/nav/head/footer noise."""

    SKIP = {"script", "style", "noscript", "head", "template", "svg", "nav", "footer"}
    BLOCK = {"p", "div", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6",
             "br", "section", "article", "main", "table", "ul", "ol", "dt", "dd", "a",
             "span", "button", "form", "label"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.lines = []
        self.buf = []
        self.links = []

    def _flush(self):
        text = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        if text:
            self.lines.append(text)
        self.buf = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip_depth += 1
        if tag in self.BLOCK:
            self._flush()
        if tag == "a" and not self.skip_depth:
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip_depth:
            self.skip_depth -= 1
        if tag in self.BLOCK:
            self._flush()

    def handle_data(self, data):
        if not self.skip_depth:
            self.buf.append(data)

    def close(self):
        super().close()
        self._flush()


def extract_text(page_html, ignore_patterns):
    # Prefer the <main> element if present, so header/menus don't trigger alerts.
    m = re.search(r"<main\b.*?</main>", page_html, re.S | re.I)
    fragment = m.group(0) if m else page_html
    p = TextExtractor()
    p.feed(fragment)
    p.close()
    lines = []
    for line in p.lines:
        if any(rx.search(line) for rx in ignore_patterns):
            continue
        if not lines or lines[-1] != line:  # drop consecutive duplicates
            lines.append(line)
    return lines


# ---------------------------------------------------------------- network

def fetch(url, timeout):
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en",
        "Cache-Control": "no-cache",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        charset = r.headers.get_content_charset() or "utf-8"
        return r.status, r.read().decode(charset, errors="replace")


def ntfy(args, title, message, priority="urgent", tags="ticket", click=None):
    url = f"{args.server.rstrip('/')}/{args.topic}"
    headers = {
        # HTTP headers must be latin-1; strip anything else from the title
        "Title": title.encode("latin-1", "replace").decode("latin-1"),
        "Priority": priority,
        "Tags": tags,
    }
    if click:
        headers["Click"] = click
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"
    req = urllib.request.Request(url, data=message.encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
    except Exception as e:  # never let a notification failure kill the loop
        log(f"ntfy send failed: {e}")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------- state

def load_state(path):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return {}


def save_state(path, state):
    tmp = Path(path).with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    tmp.replace(path)


# ---------------------------------------------------------------- main loop

def check_once(args, state, ignore_patterns):
    status, body = fetch(args.url, args.timeout)
    lines = extract_text(body, ignore_patterns)
    digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()

    prev_lines = state.get("lines")
    prev_digest = state.get("digest")
    state.update(lines=lines, digest=digest, last_ok=time.time(), failures=0)

    if prev_digest is None:
        log(f"Baseline stored ({len(lines)} text lines, HTTP {status}).")
        if args.verbose:
            print("\n".join(lines))
        if args.notify_start:
            ntfy(args, "40C3 watcher started", f"Watching {args.url}\n\n" +
                 "\n".join(lines[:15]), priority="urgent", tags="eyes", click=args.url)
        return

    if digest == prev_digest:
        log("No change.")
        return

    diff = list(difflib.unified_diff(prev_lines, lines, lineterm="", n=0))
    added = [l[1:] for l in diff if l.startswith("+") and not l.startswith("+++")]
    removed = [l[1:] for l in diff if l.startswith("-") and not l.startswith("---")]
    log(f"Change detected: +{len(added)} / -{len(removed)} lines")

    page_text = "\n".join(lines).lower()
    if args.empty_text:
        if args.empty_text.lower() in page_text:
            log(f"Empty-state text {args.empty_text!r} still present; not notifying.")
            return
        title = "40C3: second-hand tickets may be available!"
    else:
        title = "40C3 second-hand page changed"

    parts = []
    if added:
        parts.append("New:\n" + "\n".join(f"+ {l}" for l in added[:20]))
    if removed:
        parts.append("Gone:\n" + "\n".join(f"- {l}" for l in removed[:10]))
    message = ("\n\n".join(parts) or "Content changed.")[:3500]
    ntfy(args, title, message, priority="urgent" if added else "default",
         tags="rotating_light,ticket" if added else "ticket", click=args.url)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--topic", required=True, help="ntfy topic name")
    ap.add_argument("--server", default="https://ntfy.sh", help="ntfy server (default: https://ntfy.sh)")
    ap.add_argument("--token", help="ntfy access token, if your server/topic needs auth")
    ap.add_argument("--url", default=DEFAULT_URL, help="page to watch")
    ap.add_argument("--interval", type=int, default=60, help="seconds between checks (default 60, min 20)")
    ap.add_argument("--timeout", type=int, default=20, help="HTTP timeout in seconds")
    ap.add_argument("--empty-text", help="text shown when nothing is on offer; only alert when it's gone "
                                         "(case-insensitive substring, e.g. 'no tickets')")
    ap.add_argument("--ignore", action="append", default=[],
                    help="regex for lines to ignore (e.g. timestamps); repeatable")
    ap.add_argument("--state", default="ccc_secondhand_state.json", help="state file path")
    ap.add_argument("--once", action="store_true", help="check once and exit (for cron/systemd timers)")
    ap.add_argument("--notify-start", action="store_true", help="send a test push when the baseline is stored")
    ap.add_argument("--error-alert-after", type=int, default=10,
                    help="push a warning after this many consecutive failed fetches (0 = never)")
    ap.add_argument("-v", "--verbose", action="store_true", help="print extracted page text at baseline")
    args = ap.parse_args()
    args.interval = max(20, args.interval)

    ignore_patterns = [re.compile(p, re.I) for p in args.ignore]
    state = load_state(args.state)

    while True:
        try:
            check_once(args, state, ignore_patterns)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            state["failures"] = state.get("failures", 0) + 1
            log(f"Fetch failed ({state['failures']}x in a row): {e}")
            if args.error_alert_after and state["failures"] == args.error_alert_after:
                ntfy(args, "40C3 watcher: page unreachable",
                     f"{state['failures']} failed checks in a row.\nLast error: {e}",
                     priority="default", tags="warning")
        save_state(args.state, state)

        if args.once:
            break
        # jitter so we don't hit the server on an exact rhythm
        time.sleep(args.interval + random.uniform(0, args.interval * 0.2))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)

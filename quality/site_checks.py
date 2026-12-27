"""Project-owned site checks; only the checked-out local site is exercised."""
import argparse
from functools import partial
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from threading import Thread
from urllib.parse import unquote, urlsplit

ROUTES = {"/": "index.html", "/about.html": "about.html", "/contacts.html": "contacts.html"}
WIDTHS = (1280, 390)


class Document(HTMLParser):
    def __init__(self):
        super().__init__()
        self.h1 = 0
        self.nav_depth = 0
        self.links = []
        self.current = []
        self.styles = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "h1":
            self.h1 += 1
        if tag == "nav":
            self.nav_depth += 1
        if tag == "a" and self.nav_depth and attrs.get("href"):
            self.links.append(attrs["href"])
            if attrs.get("aria-current") == "page":
                self.current.append(attrs["href"])
        if tag == "link" and attrs.get("rel") == "stylesheet":
            self.styles.append(attrs.get("href"))

    def handle_endtag(self, tag):
        if tag == "nav":
            self.nav_depth -= 1


def check_page(root, route):
    doc = Document()
    doc.feed((root / ROUTES[route]).read_text(encoding="utf-8"))
    doc.close()
    assert doc.h1 == 1, "one main heading required"
    assert set(ROUTES) <= set(doc.links), "missing navigation route"
    assert doc.current and set(doc.current) == {route}, "incorrect current navigation route"
    assert "/style.css" in doc.styles, "missing site stylesheet"


def check_css(root):
    css = (root / "style.css").read_text(encoding="utf-8")
    for match in re.finditer(r"""url\(\s*(['"]?)(.*?)\1\s*\)""", css, re.I):
        url = urlsplit(match.group(2))
        if url.scheme or url.netloc or not url.path:
            continue
        target = (root / unquote(url.path).lstrip("/")).resolve()
        target.relative_to(root)
        assert target.is_file(), "missing CSS resource"


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def browser_checks(root):
    from playwright.sync_api import sync_playwright
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root))) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=["--no-sandbox"])
                try:
                    for width in WIDTHS:
                        for route in ROUTES:
                            context = browser.new_context(viewport={"width": width, "height": 900}, service_workers="block")
                            context.route("**/*", lambda request: request.continue_() if request.request.url.startswith(origin + "/") else request.abort())
                            try:
                                page = context.new_page()
                                failures = []
                                page.on("response", lambda response: failures.append(response.status) if response.url.startswith(origin + "/") and response.status >= 400 else None)
                                page.on("requestfailed", lambda request: failures.append("local request failed") if request.url.startswith(origin + "/") else None)
                                response = page.goto(origin + route, wait_until="load", timeout=15000)
                                assert response and response.ok, "page load failed"
                                assert page.locator("main h1").count() == 1 and page.locator("main h1").is_visible(), "heading not rendered"
                                assert page.evaluate("document.styleSheets.length > 0"), "stylesheet not loaded"
                                assert page.evaluate("Array.from(document.images).every(i => i.complete && i.naturalWidth > 0)"), "image not rendered"
                                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), "horizontal overflow"
                                assert not failures, "local resource failure"
                                for destination in ROUTES:
                                    page.locator(f'header nav a[href="{destination}"]').click(timeout=5000)
                                    page.wait_for_url(origin + destination, timeout=5000)
                                    assert page.locator("main h1").is_visible(), "navigated page not visible"
                                assert not failures, "navigation resource failure"
                                yield f"{width}:{route}", None
                            except Exception as exc:
                                yield f"{width}:{route}", type(exc).__name__ + ": " + str(exc)[:180]
                            finally:
                                context.close()
                finally:
                    browser.close()
        finally:
            server.shutdown()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("static", "browser"))
    parser.add_argument("--root", type=Path, default=Path("/source"))
    args = parser.parse_args()
    root = args.root.resolve()
    planned = 4 if args.mode == "static" else len(ROUTES) * len(WIDTHS)
    results = []
    if args.mode == "static":
        for name, operation in [(route, lambda r=route: check_page(root, r)) for route in ROUTES] + [("css", lambda: check_css(root))]:
            try:
                operation()
                results.append((name, None))
            except Exception as exc:
                results.append((name, type(exc).__name__ + ": " + str(exc)[:180]))
    else:
        results.extend(browser_checks(root))
    failures = sum(error is not None for _, error in results)
    for name, error in results:
        if error:
            print(f"{name}: {error}")
    print(json.dumps({"planned": planned, "completed": len(results), "skipped": planned - len(results), "failures": failures}))
    return int(bool(failures or len(results) != planned))


if __name__ == "__main__":
    raise SystemExit(main())

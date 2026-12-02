#!/usr/bin/env python3
"""
inspect_markets.py - READ-ONLY inspector for SureBetAfrica match pages.

Prints how the Over/Under, GG/NG (both teams to score) and Double Chance tabs
are built in the raw HTML, so the real parser can be written correctly.
It writes NOTHING to D1 and needs no secrets.

Pages inspected: the first KENYA_PAGES Kenya matches of today, plus the same
match on the Nigeria page.

Output (out/inspect/):
  report.md              compact structure report (paste this into the chat)
  fixture_<region>_<slug>.html   raw HTML of each inspected page

Environment variables:
  INSPECT_OUT          output folder (default out/inspect)
  INSPECT_KENYA_PAGES  how many Kenya match pages to inspect (default 2)
"""
import html as html_lib
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

BASE = "https://www.surebetafrica.com"
OUT = Path(os.environ.get("INSPECT_OUT", "out/inspect"))
KENYA_PAGES = int(os.environ.get("INSPECT_KENYA_PAGES", "2"))
TIMEOUT_S = 30
SLEEP_S = 1.0
MAX_REPORT_CHARS = 18000

FIX_RE = re.compile(
    r'href=["\'](/(?:kenya|nigeria|ghana)/leagues/[a-z0-9-]+/(\d{4}-\d{2}-\d{2})/([a-z0-9-]+))["\']', re.I)


def log(*args):
    print(*args, flush=True)


def clean(text):
    return re.sub(r"\s+", " ", html_lib.unescape(text or "")).strip()


def to_text(value):
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def page_html(page):
    value = getattr(page, "html_content", None)
    return to_text(value) if value else to_text(getattr(page, "body", b""))


def http_get(url):
    from scrapling.fetchers import Fetcher
    last = None
    for _ in range(2):
        try:
            try:
                page = Fetcher.get(url, stealthy_headers=True, impersonate="chrome", timeout=TIMEOUT_S)
            except Exception:
                page = Fetcher.get(url, timeout=TIMEOUT_S)
            status = getattr(page, "status", None)
            if status == 200:
                return page_html(page), status
            last = status
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(2)
    return "", last


# ---------------------------------------------------------------- structure
def attrs_brief(el, skip=("class", "id", "style")):
    return {k: v[:40] for k, v in el.attrib.items() if k not in skip}


def tab_triggers(doc):
    seen, out = set(), []
    for el in doc.xpath('//*[@data-bs-target or @data-target or @aria-controls or '
                        '(self::a and starts-with(@href,"#") and string-length(@href)>1)]'):
        tgt = (el.get("data-bs-target") or el.get("data-target") or el.get("aria-controls")
               or el.get("href") or "").lstrip("#")
        label = clean(el.text_content())[:30]
        key = (tgt, label)
        if tgt and key not in seen:
            seen.add(key)
            out.append((tgt, label, el.tag))
    return out[:50]


def table_lines(tbl, max_rows=4):
    lines = []
    heads = [clean(th.text_content()) for th in tbl.xpath(".//th")]
    rows = [tr for tr in tbl.xpath(".//tr") if tr.xpath("./td")]
    lines.append(f"      table id={tbl.get('id')!r} class={(tbl.get('class') or '')[:50]!r} "
                 f"headers={heads} rows={len(rows)}")
    for tr in rows[:max_rows]:
        imgs = tr.xpath(".//img")
        book = ""
        if imgs:
            book = imgs[0].get("alt") or (imgs[0].get("src") or "").rsplit("/", 1)[-1]
        cells = [(clean(td.text_content())[:14], (td.get("class") or "")[:30]) for td in tr.xpath("./td")]
        lines.append(f"        row book={book!r} cells={cells} tr_attrs={attrs_brief(tr)}")
    return lines


def inspect_markup(markup, label):
    import lxml.html
    lines = [f"### {label}", ""]
    try:
        doc = lxml.html.fromstring(markup)
    except Exception as exc:
        return [f"### {label}", f"- could not parse HTML: {type(exc).__name__}: {exc}", ""]

    triggers = tab_triggers(doc)
    lines.append("Tab triggers (target -> label):")
    for tgt, text, tag in triggers:
        lines.append(f"- #{tgt} -> {text!r} <{tag}>")
    lines.append("")

    ids = []
    for el in doc.xpath('//*[starts-with(@id,"pills-")]'):
        if el.get("id") not in ids:
            ids.append(el.get("id"))
    for tgt, _, _ in triggers:
        if tgt not in ids and doc.xpath(f'//*[@id="{tgt}"]'):
            ids.append(tgt)
    lines.append(f"Panel ids found: {ids}")
    lines.append("")

    sample_html = None
    for pid in ids[:20]:
        els = doc.xpath(f'//*[@id="{pid}"]')
        if not els:
            continue
        el = els[0]
        nested = [n.get("id") for n in el.xpath(".//*[@id]") if n.get("id") != pid][:15]
        tables = el.xpath(".//table")
        text = clean(el.text_content())
        lines.append(f"- #{pid} <{el.tag} class={(el.get('class') or '')[:50]!r}> "
                     f"tables={len(tables)} nested_ids={nested}")
        lines.append(f"    text starts: {text[:140]!r}")
        for tbl in tables[:6]:
            lines.extend(table_lines(tbl))
            if sample_html is None and re.search(r"\bover\b", tbl.text_content(), re.I):
                sample_html = clean(lxml.html.tostring(tbl, encoding="unicode"))[:1500]
    lines.append("")

    if sample_html:
        lines += ["First table containing 'Over' (collapsed HTML, 1500 chars):", "", "```html",
                  sample_html, "```", ""]

    # fallback: any table anywhere that mentions Over / Yes / 1X
    if not ids:
        lines.append("No pills-* panels found. All tables on the page:")
        for tbl in doc.xpath("//table")[:8]:
            lines.extend(table_lines(tbl))
        lines.append("")

    data_attrs = sorted({k for el in doc.xpath("//*[@*]") for k in el.attrib if k.startswith("data-")})
    lines.append(f"data-* attribute names on the page: {data_attrs[:40]}")
    lines.append("")
    return lines


# ---------------------------------------------------------------- main
def main():
    OUT.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    report = [f"# SureBetAfrica market structure", "", f"Run at {now.isoformat(timespec='seconds')} UTC", ""]
    try:
        markup, status = http_get(f"{BASE}/kenya")
        report.append(f"Kenya region page: status {status}, {len(markup)} chars")
        fixtures, seen = [], set()
        for m in FIX_RE.finditer(markup):
            if m.group(1) not in seen:
                seen.add(m.group(1))
                fixtures.append((m.group(1), m.group(2), m.group(3)))
        today = now.date().isoformat()
        todays = [f for f in fixtures if f[1] == today] or fixtures
        report.append(f"fixtures found: {len(fixtures)}; using up to {KENYA_PAGES} Kenya pages")
        report.append("")
        targets = [("kenya", f[0], f[2]) for f in todays[:KENYA_PAGES]]
        if targets:
            first = targets[0]
            targets.append(("nigeria", first[1].replace("/kenya/", "/nigeria/", 1), first[2]))
        for region, path, slug in targets:
            time.sleep(SLEEP_S)
            page_markup, page_status = http_get(BASE + path)
            log(f"{region} {slug}: status {page_status}, {len(page_markup)} chars")
            if page_markup:
                (OUT / f"fixture_{region}_{slug}.html").write_text(page_markup, encoding="utf-8")
                report.extend(inspect_markup(page_markup, f"{region} / {slug} (status {page_status})"))
            else:
                report.append(f"### {region} / {slug}: no page (status {page_status})")
                report.append("")
        if not targets:
            report.append("No fixtures found on the Kenya page, nothing to inspect.")
    except Exception as exc:
        report.append(f"ERROR: {type(exc).__name__}: {exc}")
        report.append("```")
        report.append(traceback.format_exc()[-1500:])
        report.append("```")

    text = "\n".join(report) + "\n"
    if len(text) > MAX_REPORT_CHARS:
        text = text[:MAX_REPORT_CHARS] + "\n...(truncated)\n"
    (OUT / "report.md").write_text(text, encoding="utf-8")
    print("\n" + text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

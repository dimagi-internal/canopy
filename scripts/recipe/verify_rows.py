#!/usr/bin/env python3
"""Precision proxy for a contact list: does each row's Source page load and name the row?

For each row: fetch the Source URL (browser UA, 20s), extract text (HTML; PDF via pdftotext if present),
and call the row `grounded` when the name's acronym or most of its significant words appear in the page.
Outcomes: grounded | name_absent | unreachable | no_source. Also flags an email in the email column that
appears on no fetched page (Source or Email source) as `email_unseen`.

Usage: python -m scripts.recipe.verify_rows --csv list.csv [--filter Col=Val] [--out verdicts.csv] [--workers 16]
Stdlib only (+ optional pdftotext binary).
"""
import argparse, csv, html, json, re, shutil, subprocess, sys, tempfile, unicodedata, urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
STOP = {"ong", "ngo", "association", "the", "of", "for", "and", "de", "des", "du", "la", "le", "les", "et",
        "pour", "en", "inc", "ltd", "dr", "pr", "prof", "a", "l", "d", "in", "on", "au", "aux", "–", "-"}
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_cache = {}


def fold(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c)).lower()


def fetch(url):
    if url in _cache:
        return _cache[url]
    text = None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en,fr;q=0.8"})
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read(6_000_000)
            ctype = r.headers.get("Content-Type", "")
        if body[:5] == b"%PDF-" or "pdf" in ctype:
            if shutil.which("pdftotext"):
                with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
                    f.write(body); f.flush()
                    text = subprocess.run(["pdftotext", "-q", f.name, "-"], capture_output=True,
                                          timeout=60).stdout.decode("utf-8", "replace")
            else:
                text = body.decode("latin-1", "replace")
        else:
            raw = body.decode("utf-8", "replace")
            # Cloudflare email protection
            for enc in re.findall(r'data-cfemail="([0-9a-f]+)"', raw):
                k = int(enc[:2], 16)
                raw += " " + "".join(chr(int(enc[i:i + 2], 16) ^ k) for i in range(2, len(enc), 2))
            raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
            text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    except Exception:
        text = None
    _cache[url] = text
    return text


def first_url(s):
    m = re.search(r"https?://[^\s;,]+", s or "")
    return m.group(0).rstrip(").") if m else None


def grounded(name, text):
    t = fold(text)
    acr = [fold(a) for a in re.findall(r"\b[A-Z][A-Z0-9+&]{2,}\b", name)]
    if any(re.search(r"\b" + re.escape(a) + r"\b", t) for a in acr):
        return True
    base = re.split(r"\s[–—-]\s|\(", name)[0]
    words = [w for w in re.split(r"[^a-z0-9]+", fold(base)) if len(w) > 2 and w not in STOP]
    if not words:
        return False
    hit = sum(1 for w in words if w in t)
    return hit / len(words) >= 0.6


def check(row, name_col, src_cols, email_col):
    name = row.get(name_col, "")
    urls = [u for u in (first_url(row.get(c, "")) for c in src_cols) if u]
    if not urls:
        return {"verdict": "no_source", "email": ""}
    texts = [fetch(u) for u in dict.fromkeys(urls)]
    live = [t for t in texts if t]
    if not live:
        v = "unreachable"
    else:
        v = "grounded" if any(grounded(name, t) for t in live) else "name_absent"
    emails = EMAIL.findall(row.get(email_col, "") or "")
    e = ""
    if emails and live:
        seen = " ".join(fold(t) for t in live)
        e = "email_seen" if all(fold(x) in seen for x in emails) else "email_unseen"
    elif emails:
        e = "email_unchecked"
    return {"verdict": v, "email": e}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True)
    ap.add_argument("--filter", action="append", default=[])
    ap.add_argument("--name-col", default="Name")
    ap.add_argument("--src-cols", default="Source,Email source,Website")
    ap.add_argument("--email-col", default="Email or contact channel")
    ap.add_argument("--out")
    ap.add_argument("--workers", type=int, default=16)
    a = ap.parse_args()
    rows = list(csv.DictReader(open(a.csv, newline="", encoding="utf-8-sig")))
    for f in a.filter:
        k, v = f.split("=", 1)
        rows = [r for r in rows if fold(r.get(k, "")).strip() == fold(v).strip()]
    src = a.src_cols.split(",")
    with ThreadPoolExecutor(a.workers) as ex:
        res = list(ex.map(lambda r: check(r, a.name_col, src, a.email_col), rows))
    from collections import Counter
    by_tab = {}
    for r, v in zip(rows, res):
        by_tab.setdefault(r.get("Tab", ""), Counter())[v["verdict"]] += 1
    summary = {"rows": len(rows), "verdicts": Counter(v["verdict"] for v in res),
               "email": Counter(v["email"] for v in res if v["email"]), "by_tab": by_tab}
    n_checkable = sum(summary["verdicts"][k] for k in ("grounded", "name_absent"))
    summary["grounded_rate"] = round(summary["verdicts"]["grounded"] / n_checkable, 2) if n_checkable else None
    if a.out:
        with open(a.out, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Tab", a.name_col, "verdict", "email"])
            for r, v in zip(rows, res):
                w.writerow([r.get("Tab", ""), r.get(a.name_col, ""), v["verdict"], v["email"]])
    print(json.dumps(summary, indent=1, ensure_ascii=False, default=dict))


if __name__ == "__main__":
    sys.exit(main())

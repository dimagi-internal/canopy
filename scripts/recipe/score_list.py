#!/usr/bin/env python3
"""Score a generated contact list against a reference list (recall per group, overlap, field coverage).

Generic: any two CSVs with a name column, an optional group column (tab) and optional url/email columns.
A row matches a reference row when their normalised names share a key: full normalised name, an acronym
(an ALL-CAPS token of 3+ letters, or the initials of a long name), or a registrable domain taken from
website/email/source columns. Matching ignores the group, so a row found in the wrong tab still counts
as found (reported separately as `cross_group`).

A shared domain or acronym (several rows of one file citing the same ministry or newspaper) is dropped as
a key, so it cannot pair unrelated rows.

`universe_estimate` per group is a Lincoln-Petersen size estimate from the two lists' overlap: when two
good lists overlap little, the reference is not ground truth and recall against it understates a run.

Usage: python -m scripts.recipe.score_list --run run.csv --ref ref.csv [--filter Country=Benin] [--json out.json]
Stdlib only.
"""
import argparse, csv, json, re, sys, unicodedata
from collections import defaultdict

STOP = {"ong", "ngo", "association", "the", "of", "for", "and", "de", "des", "du", "la", "le", "les", "et",
        "pour", "en", "inc", "ltd", "liberia", "benin", "bénin", "organisation", "organization", "national",
        "nationale", "a", "l", "d", "in", "on", "au", "aux"}
GENERIC_DOMAINS = {"gmail.com", "yahoo.com", "yahoo.fr", "hotmail.com", "outlook.com", "facebook.com",
                   "linkedin.com", "who.int", "unicef.org", "google.com", "docs.google.com", "x.com",
                   "twitter.com", "instagram.com", "youtube.com", "wikipedia.org", "pubmed.ncbi.nlm.nih.gov",
                   "pmc.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov", "reliefweb.int", "afro.who.int", "medbox.org",
                   "researchgate.net", "idealist.org", "devex.com", "fundsforngos.org", "unfpa.org"}
EMAIL = re.compile(r"[\w.+-]+@([\w-]+\.[\w.-]+)")
URL = re.compile(r"https?://([^/\s;,]+)")


def fold(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c)).lower()


def domain(host):
    host = host.lower().strip(".")
    host = re.sub(r"^www\d?\.", "", host)
    parts = host.split(".")
    if len(parts) > 2 and parts[-2] in {"co", "org", "gov", "com", "ac", "net", "or"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def keys(row, name_col, url_cols):
    name = row.get(name_col) or ""
    out = set()
    words = [w for w in re.split(r"[^a-z0-9]+", fold(name)) if w and w not in STOP]
    if words:
        out.add("n:" + " ".join(words))
    for tok in re.findall(r"\b[A-Z][A-Z0-9+&]{2,}\b", name):
        if fold(tok) not in STOP:
            out.add("a:" + fold(tok))
    if len(words) >= 3:
        out.add("a:" + "".join(w[0] for w in words))
    for c in url_cols:
        v = row.get(c) or ""
        for h in URL.findall(v) + EMAIL.findall(v):
            d = domain(h)
            if d and d not in GENERIC_DOMAINS and "." in d:
                out.add("d:" + d)
    return out


def load(path, flt):
    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8-sig")))
    for k, v in flt.items():
        rows = [r for r in rows if fold(r.get(k, "")).strip() == fold(v).strip()]
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--ref", required=True)
    ap.add_argument("--filter", action="append", default=[], help="Col=Value, applied to both files")
    ap.add_argument("--name-col", default="Name")
    ap.add_argument("--group-col", default="Tab")
    ap.add_argument("--email-col", default="Email or contact channel")
    ap.add_argument("--url-cols", default="Website,Email or contact channel")
    ap.add_argument("--json")
    a = ap.parse_args()
    flt = dict(f.split("=", 1) for f in a.filter)
    url_cols = a.url_cols.split(",")
    run, ref = load(a.run, flt), load(a.ref, flt)
    rk = [keys(r, a.name_col, url_cols) for r in run]
    fk = [keys(r, a.name_col, url_cols) for r in ref]
    # A domain or acronym shared by several rows of one file (a ministry, a newspaper) identifies none of them.
    for ks_list in (rk, fk):
        freq = defaultdict(int)
        for ks in ks_list:
            for k in ks:
                freq[k] += 1
        for ks in ks_list:
            for k in [k for k in ks if k[0] in "da" and freq[k] > 1]:
                ks.discard(k)
    index = defaultdict(set)
    for i, ks in enumerate(rk):
        for k in ks:
            index[k].add(i)
    groups = sorted({r.get(a.group_col, "") for r in ref} | {r.get(a.group_col, "") for r in run})
    res = {"filter": flt, "groups": {}, "matches": [], "missed": [], "new": []}
    run_matched = set()
    for j, r in enumerate(ref):
        hits = set().union(*(index.get(k, set()) for k in fk[j])) if fk[j] else set()
        if hits:
            i = min(hits)
            run_matched |= hits
            res["matches"].append({"ref": r[a.name_col], "run": run[i][a.name_col],
                                   "ref_group": r.get(a.group_col), "run_group": run[i].get(a.group_col)})
        else:
            res["missed"].append({"name": r[a.name_col], "group": r.get(a.group_col)})
    res["new"] = [{"name": run[i][a.name_col], "group": run[i].get(a.group_col)}
                  for i in range(len(run)) if i not in run_matched]
    has_email = lambda r: bool(EMAIL.search(r.get(a.email_col) or ""))
    for g in groups:
        R = [r for r in ref if r.get(a.group_col) == g]
        N = [r for r in run if r.get(a.group_col) == g]
        found = [m for m in res["matches"] if m["ref_group"] == g]
        res["groups"][g] = {
            "ref": len(R), "run": len(N), "found": len(found),
            "recall": round(len(found) / len(R), 2) if R else None,
            "cross_group": sum(1 for m in found if m["run_group"] != g),
            "run_email_rate": round(sum(map(has_email, N)) / len(N), 2) if N else None,
            "ref_email_rate": round(sum(map(has_email, R)) / len(R), 2) if R else None,
            # Lincoln-Petersen: treat the two lists as independent samples of one universe. Rough, and
            # biased low when both lists favour the same easy-to-find rows; read it as an order of size.
            "universe_estimate": round(len(R) * len(N) / len(found)) if found and N else None,
        }
    tot_ref = len(ref)
    res["overall"] = {"ref": tot_ref, "run": len(run), "found": len(res["matches"]),
                      "recall": round(len(res["matches"]) / tot_ref, 2) if tot_ref else None,
                      "new_rows": len(res["new"]),
                      "run_email_rate": round(sum(map(has_email, run)) / len(run), 2) if run else None,
                      "ref_email_rate": round(sum(map(has_email, ref)) / tot_ref, 2) if tot_ref else None}
    if a.json:
        json.dump(res, open(a.json, "w"), indent=2, ensure_ascii=False)
    print(json.dumps({"overall": res["overall"], "groups": res["groups"]}, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())

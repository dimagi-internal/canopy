"""scripts/recipe: the list scorer used by recipe-eval."""

import csv
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).parent.parent
H = ["Tab", "Country", "Name", "Website", "Email or contact channel", "Source"]


def _csv(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(H)
        w.writerows(rows)
    return path


def _score(tmp_path, ref, run, *extra):
    out = tmp_path / "o.json"
    subprocess.run([sys.executable, "-m", "scripts.recipe.score_list", "--ref", str(ref), "--run", str(run),
                    "--json", str(out), *extra], cwd=REPO, check=True, capture_output=True)
    return json.loads(out.read_text())


def test_matches_on_name_acronym_and_own_domain(tmp_path):
    ref = _csv(tmp_path / "ref.csv", [
        ["Applicants", "Benin", "ABPF – Association Béninoise pour la Promotion de la Famille", "", "", ""],
        ["Applicants", "Benin", "DEDRAS – Organisation pour le Développement Durable", "https://www.dedras.org", "", ""],
        ["Connectors", "Benin", "UNFPA Bénin", "", "", ""],
        ["Portals", "Benin", "Some Portal", "", "", ""],
    ])
    run = _csv(tmp_path / "run.csv", [
        ["Applicants", "Benin", "ABPF", "", "info@abpf.bj", ""],
        ["Applicants", "Benin", "DEDRAS ONG", "https://dedras.org/contact", "", ""],
        ["Connectors", "Benin", "UNFPA Benin", "", "", ""],
        ["Applicants", "Benin", "New Org", "", "", ""],
    ])
    d = _score(tmp_path, ref, run)
    assert d["overall"]["found"] == 3
    assert d["groups"]["Portals"]["recall"] == 0.0
    assert [n["name"] for n in d["new"]] == ["New Org"]
    assert d["overall"]["run_email_rate"] == 0.25


def test_shared_source_domain_does_not_pair_unrelated_rows(tmp_path):
    # Two reference rows and two run rows all cite one newspaper; none share a name.
    ref = _csv(tmp_path / "ref.csv", [
        ["Applicants", "Liberia", "Alpha Women Group", "https://frontpageafricaonline.com/a", "", ""],
        ["Applicants", "Liberia", "Beta Health Trust", "https://frontpageafricaonline.com/b", "", ""],
    ])
    run = _csv(tmp_path / "run.csv", [
        ["Applicants", "Liberia", "Gamma Care", "https://frontpageafricaonline.com/c", "", ""],
        ["Applicants", "Liberia", "Delta Aid", "https://frontpageafricaonline.com/d", "", ""],
    ])
    assert _score(tmp_path, ref, run)["overall"]["found"] == 0


def test_filter_and_universe_estimate(tmp_path):
    ref = _csv(tmp_path / "ref.csv", [["Applicants", "Benin", f"Org {i}", "", "", ""] for i in range(4)]
               + [["Applicants", "Niger", "Org 9", "", "", ""]])
    run = _csv(tmp_path / "run.csv", [["Applicants", "Benin", f"Org {i}", "", "", ""] for i in (0, 1, 7, 8)])
    d = _score(tmp_path, ref, run, "--filter", "Country=Benin")
    g = d["groups"]["Applicants"]
    assert (g["ref"], g["run"], g["found"]) == (4, 4, 2)
    assert g["universe_estimate"] == 8

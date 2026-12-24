"""scripts/compare/blind: a comparison stays blind, and its count refuses holes."""
import json
import random

import pytest

from scripts.compare import blind


def _put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value))


@pytest.fixture
def root(tmp_path):
    _put(tmp_path / "compare.json", {"change": "with the skill", "telltales": ["project_skill"],
                                     "tasks": {"t1": {"request": "Fix it", "criteria": ["whole problem"]}}})
    for arm in blind.ARMS:
        _put(tmp_path / f"runs/t1/{arm}/report.md", f"result of {arm[0]}\nI called PROJECT_SKILL first\n")
        _put(tmp_path / f"runs/t1/{arm}/check.json", {"passed": True, "evidence": f"ran {arm}"})
    return tmp_path


def _judge(root, name, better_arm, task="t1", met=True):
    key = json.loads((root / "key.json").read_text())[task]
    label = next((x for x, arm in key.items() if arm == better_arm), "tie")
    _put(root / f"judgments/{task}-{name}.json",
         {"better": label, "why": "w", "met": {x: {"whole problem": met} for x in "XY"}})


def test_pack_hides_the_change_and_the_check(root):
    assert blind.pack(root) == {"t1": {"base": 1, "change": 1}}
    seen = [p for p in (root / "blind").rglob("*") if p.is_file()]
    assert sorted(p.name for p in seen) == ["report.md", "report.md", "task.json"]
    for p in seen:
        assert "skill" not in p.read_text().lower()


def test_labels_are_not_fixed_to_an_arm(root):
    got = set()
    for seed in range(20):
        (root / "key.json").unlink(missing_ok=True)
        blind.pack(root, random.Random(seed))
        got.add(json.loads((root / "key.json").read_text())["t1"]["X"])
    assert got == set(blind.ARMS)


def test_pack_refuses_what_would_leak_or_be_missing(root):
    _put(root / "runs/t1/base/project_skill.md", "x")
    with pytest.raises(blind.CompareError, match="name gives the change away"):
        blind.pack(root)
    (root / "runs/t1/base/project_skill.md").unlink()
    (root / "runs/t1/base/shot.png").write_bytes(b"\x89PNG\xff\xfe")
    with pytest.raises(blind.CompareError, match="not text"):
        blind.pack(root)
    (root / "runs/t1/base/shot.png").unlink()
    (root / "runs/t1/change/check.json").unlink()
    with pytest.raises(blind.CompareError, match="missing"):
        blind.pack(root)
    assert not (root / "key.json").exists() and not (root / "blind").exists()


def test_pack_once(root):
    blind.pack(root)
    with pytest.raises(blind.CompareError, match="already packed"):
        blind.pack(root)


def test_judges_who_agree_decide_and_who_disagree_tie(root):
    blind.pack(root)
    _judge(root, "a", "change")
    _judge(root, "b", "change")
    assert blind.tally(root)[0]["better"] == "change"
    _judge(root, "b", "base")
    row = blind.tally(root)[0]
    assert (row["better"], row["by"]) == ("tie", "judges disagree")


@pytest.mark.parametrize("base,change,better", [(True, False, "base"), (False, False, "neither"), (None, None, "change")])
def test_the_check_outranks_the_judges(root, base, change, better):
    _put(root / "runs/t1/base/check.json", {"passed": base})
    _put(root / "runs/t1/change/check.json", {"passed": change})
    blind.pack(root)
    _judge(root, "a", "change")
    _judge(root, "b", "change")
    assert blind.tally(root)[0]["better"] == better


def test_tally_refuses_a_hole(root):
    blind.pack(root)
    _judge(root, "a", "change")
    with pytest.raises(blind.CompareError, match="has 1 judgments"):
        blind.tally(root)
    _put(root / "judgments/t1-b.json", {"better": "X", "met": {"X": {"whole problem": True}, "Y": {}}})
    with pytest.raises(blind.CompareError, match="every criterion of Y"):
        blind.tally(root)


def test_a_task_does_not_count_its_longer_named_neighbour(root):
    spec = json.loads((root / "compare.json").read_text())
    spec["tasks"]["t1-b"] = spec["tasks"]["t1"]
    _put(root / "compare.json", spec)
    for arm in blind.ARMS:
        _put(root / f"runs/t1-b/{arm}/report.md", "r")
        _put(root / f"runs/t1-b/{arm}/check.json", {"passed": True})
    blind.pack(root)
    for n in "xy":
        _judge(root, n, "base", "t1-b")
    with pytest.raises(blind.CompareError, match="task t1 has 0"):
        blind.tally(root)


def test_cli_reports_and_fails_plainly(root, capsys):
    assert blind.main(["tally", str(root)]) == 1
    assert "ERROR: missing" in capsys.readouterr().err
    assert blind.main(["pack", str(root)]) == 0
    _judge(root, "a", "change")
    _judge(root, "b", "change")
    assert blind.main(["tally", str(root)]) == 0
    assert "change better in 1" in capsys.readouterr().out

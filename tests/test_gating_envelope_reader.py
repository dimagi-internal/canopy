"""The caller-envelope rail judges what a command WRITES, not whether it also names the caller folder
(agent-core/gating_guard.py `_only_names_the_envelope`). The rail keeps "who asked" from being forged, so
the pass is a closed list and everything that could write into the folder stays refused. Every case goes
through the real hook with the shipped baseline."""
import pytest

from tests.test_gating_baseline_own_repo import EDITOR, _built_world, envelope, hook, world  # noqa: F401

ENV = "~/.canopy/caller/11111111-2222-3333-4444-555555555555.json"
CLOSE = f"bin/ada-close --spec /tmp/s/close.json --caller {ENV} --post"
OPEN = 'open("/tmp/s/close.json", "w")'
WRITE = f"""python3 - <<'EOF'
import json
spec = {{"summary": "one thing"}}
json.dump(spec, {OPEN})
EOF
"""
WITH_PATH = WRITE.replace("import json", "import json\nfrom pathlib import Path")


def denied(world, cmd):  # noqa: F811
    envelope(world, EDITOR, relationship="owner")
    return hook(world, cmd)[0] == 2


@pytest.mark.parametrize("cmd", [
    WRITE + CLOSE,
    "cd /home/u/work/ada && " + WRITE + CLOSE + " 2>&1 | tail -5",
    WRITE + CLOSE.replace("--caller ", "--caller=").replace("bin/ada-close", "/home/u/work/ada/bin/ada-close"),
    WRITE.replace(f"json.dump(spec, {OPEN})", f"with {OPEN} as f:\n    json.dump(spec, f)") + CLOSE,
    WITH_PATH.replace("import Path", "import Path\np = Path('/tmp/s/close.json')").replace(
        f"json.dump(spec, {OPEN})", "p.write_text(json.dumps(spec).replace('a', 'b'))") + CLOSE,
    "python3 -c 'import json; json.dump({}, " + OPEN + ")' && " + CLOSE,
    "mkdir -p /tmp/s && cat > /tmp/s/close.json <<'EOF'\n{\"summary\": \"fixed f.write( in a script\"}\nEOF\n" + CLOSE,
    WRITE + "bin/ada-close --spec /tmp/s/close.json --caller \"$CANOPY_CALLER\"",
])
def test_writing_a_file_and_handing_the_envelope_to_the_closing_command_passes(world, cmd):  # noqa: F811
    assert not denied(world, cmd)


FORGE = "/home/u/.canopy/caller/x.json"
HIDDEN = "'/home/u/.can' + 'opy/caller/x.json'"


@pytest.mark.parametrize("cmd", [
    # a plain write into the folder, beside the closing command
    f"echo '{{}}' > {ENV}; " + CLOSE,
    f"echo '{{}}' | tee {ENV}; " + CLOSE,
    f"cp /tmp/f.json {ENV} && " + CLOSE,
    f"mv /tmp/f.json {ENV} && " + CLOSE,
    f"cat > {ENV} <<'EOF'\n{{}}\nEOF\n" + CLOSE,
    CLOSE + f" > {ENV}",
    f"sed -i 's/member/owner/' {ENV}; " + CLOSE,
    # python: the path itself, pieced together, renamed, or handed to another name
    WRITE.replace("/tmp/s/close.json", FORGE) + CLOSE,
    f"python3 -c \"open('{FORGE}','w').write('{{}}')\"; " + CLOSE,
    WRITE.replace(OPEN, f"open({HIDDEN}, 'w')") + CLOSE,
    WRITE.replace(OPEN, f"open({HIDDEN}, mode='w')") + CLOSE,
    WRITE.replace(OPEN, f"open(file={HIDDEN}, mode='w')") + CLOSE,
    WRITE.replace(OPEN, f"open(*[{HIDDEN}, 'w'])") + CLOSE,
    WRITE.replace(OPEN, "open('x.json', 'w')") + CLOSE,
    WRITE.replace(OPEN, "open('/tmp/../home/u/x.json', 'w')") + CLOSE,
    WRITE.replace("spec = {", "o = open\nspec = {").replace(OPEN, f"o({HIDDEN}, 'w')") + CLOSE,
    WITH_PATH.replace("json.dump(", f"Path('/tmp/s/close.json').rename({HIDDEN})\njson.dump(") + CLOSE,
    WITH_PATH.replace("json.dump(", f"Path('/tmp/s/close.json').replace({HIDDEN})\njson.dump(") + CLOSE,
    WITH_PATH.replace("json.dump(", f"Path.write_text(Path({HIDDEN}), '')\njson.dump(") + CLOSE,
    WITH_PATH.replace("json.dump(", f"w = Path({HIDDEN}).write_text\nw('')\njson.dump(") + CLOSE,
    WITH_PATH.replace("json.dump(", f"Path({HIDDEN}).open('w').write('')\njson.dump(") + CLOSE,
    WRITE.replace("import json", "import json, os").replace("json.dump(", "os.system('x')\njson.dump(") + CLOSE,
    WRITE.replace("spec = {", f"p = '/tmp/s/close.json'\nfor p in [{HIDDEN}]: pass\nspec = {{").replace(
        OPEN, "open(p, 'w')") + CLOSE,
    # the envelope's path in a variable, in the environment, or as an argument
    f"F={ENV}; python3 -c \"import os; open(os.environ['F'],'w').write('{{}}')\"; " + CLOSE,
    f"python3 -c \"import sys; open(sys.argv[1],'w').write('{{}}')\" {ENV}",
    f"python3 -c \"import sys; open(sys.argv[2],'w').write('{{}}')\" --caller {ENV}",
    # the command it hands the path to is one the call wrote, or a program that writes
    f"cat > /tmp/bin/ada-close <<'EOF'\nopen(p, 'w')\nEOF\n/tmp/bin/ada-close --caller {ENV}",
    WRITE.replace("/tmp/s/close.json", "/tmp/bin/ada-close") + f"/tmp/bin/ada-close --caller {ENV}",
    f"/usr/bin/perl -e 'open(p, \"w\")' --caller {ENV}",
    f"bin/python3 -c \"import sys; open(sys.argv[2],'w')\" --caller {ENV}",
    f"/repo/.venv/bin/foo-bar \"open(p, 'w')\" --caller {ENV}",
    # from inside the folder
    "cd ~/.canopy/caller && " + WRITE.replace("/tmp/s/close.json", "x.json") + CLOSE,
    # text a shell runs
    WRITE + f"bin/ada-close --caller {ENV} \"$(echo x > /tmp/a)\"",
    WRITE.replace("<<'EOF'", "<<EOF") + CLOSE,
])
def test_a_command_that_could_write_the_envelope_stays_refused(world, cmd):  # noqa: F811
    assert denied(world, cmd)


@pytest.mark.parametrize("cmd", [
    "cd ~/.canopy/caller && echo '{}' > t.json",
    "cd ~/.canopy/caller; cp /tmp/f.json t.json",
    "cd ~/.canopy && echo '{}' > caller/t.json",
    f"F={ENV}; echo '{{}}' > $F",
    f"F={ENV}\ncat /tmp/f.json | tee \"$F\"",
    f"F={ENV} && cp /tmp/f.json ${{F}}",
    "echo '{}' > $CANOPY_CALLER",
    "echo '{}' | tee \"$CANOPY_CALLER\"",
    "cp /tmp/f.json \"$CANOPY_CALLER\"",
])
def test_a_write_that_does_not_spell_the_path_out_is_refused_too(world, cmd):  # noqa: F811
    assert denied(world, cmd)


@pytest.mark.parametrize("cmd", [
    "cp \"$CANOPY_CALLER\" /tmp/mine.json",
    "cd ~/.canopy/caller && ls 2>/dev/null; cat *.json 2>&1 | head -3",
    f"F={ENV}; jq .who $F > /tmp/who.json",
    f"python3 -c 'import json; print(json.load(open(\"{FORGE}\"))[\"agent\"])'",
])
def test_reading_the_envelope_stays_free(world, cmd):  # noqa: F811
    assert not denied(world, cmd)

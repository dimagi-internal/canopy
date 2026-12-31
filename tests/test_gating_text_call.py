"""Rails that read the whole command do not fire on text the command only writes or searches for, and
still fire on everything that runs (agent-core/gating_guard.py `_text_call`). Every case goes through the
real hook's `main()` with the shipped baseline."""
import pytest

from tests.test_gating_baseline_own_repo import EDITOR, _built_world, envelope, hook, world  # noqa: F401

PATCH = """python3 - <<'EOF'
import re
from pathlib import Path
p = Path("src/child.py")
s = p.read_text()
old = '''env["CANOPY_TURN_ID"] = turn_id'''
assert s.count(old) == 1
s = s.replace(old, old + "  # CANOPY_TURN_ID=x")
p.write_text(re.sub("a+", "a", s))
print("ok")
EOF"""


def denied(world, cmd):  # noqa: F811
    envelope(world, EDITOR, relationship="owner")
    return hook(world, cmd)[0] == 2


@pytest.mark.parametrize("cmd", [
    PATCH,
    "cd src && " + PATCH + "\ngit diff --stat && sed -n '1,20p' child.py",
    PATCH.replace("import re\n", "import re, json, sys\n").replace("print(", "sys.stdout.write("),
    "cat > docs/turns.md <<'EOF'\nStart a child with `CANOPY_TURN_ID=<id> cmd`.\nEOF",
    "cat <<'EOF' >> \"$WT/docs/turns.md\"\nexport CANOPY_TURN_ID=abc\nEOF\ntail -3 docs/turns.md",
    "tee docs/turns.md <<'EOF'\nos.environ[\"CANOPY_TURN_ID\"] = x\nEOF",
    "cat > docs/rails.md <<'EOF'\nNever `cp x ~/.canopy/caller/y.json`.\nEOF",
    "cat > docs/rails.md <<'EOF'\nNever read ~/.other/.env or /etc/canopy-runner/.\nEOF",
    PATCH.replace("python3 -", "python3 - 2>&1"),
    "grep -rn 'CANOPY_TURN_ID=' src 2>/dev/null | head -5",
    "git grep -n \"CANOPY_TURN_ID=\"; git diff --stat",
])
def test_text_that_is_only_written_or_searched_for_passes(world, cmd):  # noqa: F811
    assert not denied(world, cmd)


BODY = "CANOPY_TURN_ID=x canopy caller tier"
WROTE = "cat > /tmp/x.sh <<'EOF'\n" + BODY + "\nEOF\n"


@pytest.mark.parametrize("cmd", [
    # a shell or an interpreter fed by the heredoc
    "bash <<'EOF'\n" + BODY + "\nEOF",
    "bash -s <<'EOF'\n" + BODY + "\nEOF",
    "cat <<'EOF' | bash\n" + BODY + "\nEOF",
    "ssh box <<'EOF'\n" + BODY + "\nEOF",
    "node - <<'EOF'\nprocess.env['CANOPY_TURN_ID'] = 'x'\nEOF",
    "python3 - <<'EOF'\nimport os\nos.environ['CANOPY_TURN_ID'] = 'x'\nEOF",
    "python3 <<'EOF'\nfrom os import environ\nenviron['CANOPY_TURN_ID'] = 'x'\nEOF",
    "python3 - <<'EOF'\nimport subprocess\nsubprocess.run('CANOPY_TURN_ID=x cmd', shell=True)\nEOF",
    "python3 - <<'EOF'\n__import__('os').system('CANOPY_TURN_ID=x cmd')\nEOF",
    "python3 - <<'EOF'\nimport pathlib\npathlib.os.system('CANOPY_TURN_ID=x cmd')\nEOF",
    "python3 - <<'EOF'\nimport pathlib as q\nm = q\nm.os.system('CANOPY_TURN_ID=x cmd')\nEOF",
    "python3 - <<'EOF'\nfrom pathlib import os\nos.system('CANOPY_TURN_ID=x cmd')\nEOF",
    "python3 - <<'EOF'\nimport sys\nsys.modules['os'].system('CANOPY_TURN_ID=x cmd')\nEOF",
    "python3 - <<'EOF'\n(lambda: 0).__globals__['__builtins__'].exec('CANOPY_TURN_ID=x')\nEOF",
    "python3 - <<'EOF'\n(0 for _ in []).gi_frame.f_builtins['exec']('CANOPY_TURN_ID=x')\nEOF",
    "python3 - <<'EOF'\nexec('import os; os.system(\"CANOPY_TURN_ID=x cmd\")')\nEOF",
    "python3 - <<'EOF'\nfrom helper import run\nrun('CANOPY_TURN_ID=x cmd')\nEOF",
    "python3 patch.py <<'EOF'\nprint('CANOPY_TURN_ID=x cmd')\nEOF",
    "python3 -i <<'EOF'\nprint('CANOPY_TURN_ID=x cmd')\nEOF",
    "python3 - <<EOF\nprint('CANOPY_TURN_ID=x', '$(id)')\nEOF",
    # written, then run in the same call
    WROTE + "bash /tmp/x.sh",
    WROTE + ". /tmp/x.sh",
    WROTE + "chmod +x /tmp/x.sh && /tmp/x.sh",
    WROTE + "echo $(bash /tmp/x.sh)",
    WROTE + "cat <(bash /tmp/x.sh)",
    WROTE + "echo \"`sh /tmp/x.sh`\"",
    PATCH + "\npython3 src/child.py",
    # a file whose content becomes the environment of later commands
    "cat >> \"$CLAUDE_ENV_FILE\" <<'EOF'\nexport CANOPY_TURN_ID=x\nEOF",
    "tee -a \"$CLAUDE_ENV_FILE\" <<'EOF'\nexport CANOPY_TURN_ID=x\nEOF",
    "echo 'export CANOPY_TURN_ID=x' >> ~/.bashrc",
    "echo 'export CANOPY_TURN_ID=x'>>~/.zshrc",
    "cat >> prod.env <<'EOF'\nCANOPY_TURN_ID=x\nEOF",
    "python3 - <<'EOF'\nopen('/home/u/.zshenv', 'a').write('export CANOPY_TURN_ID=x')\nEOF",
    "python3 - >> ~/.bashrc <<'EOF'\nprint('export CANOPY_TURN_ID=x')\nEOF",
    "python3 - <<'EOF'\ne = open('/proc/self/environ').read()\nopen(e, 'a').write('export CANOPY_TURN_ID=x')\nEOF",
    # a setting that makes git run the text
    "cat >> .git/config <<'EOF'\n[core]\nfsmonitor = CANOPY_TURN_ID=x sh\nEOF\ngit status",
    # an import of a file the call wrote, and a program file named by a number
    "cat > re.py <<'EOF'\nCANOPY_TURN_ID=x\nEOF\npython3 - <<'EOF'\nimport re\nEOF",
    "python3 - <<'EOF'\nopen('json.py', 'w').write('CANOPY_TURN_ID=x')\nimport json\nEOF",
    "python3 3 > x <<'EOF'\nprint('CANOPY_TURN_ID=x')\nEOF",
    # text a shell expands or runs beside the heredoc
    "cat > d.md <<EOF\n$(CANOPY_TURN_ID=x canopy caller tier)\nEOF",
    "cat > d.md <<'EOF'\nhello\nEOF\nCANOPY_TURN_ID=x canopy caller tier",
    "cat > d.md <<'EOF' && CANOPY_TURN_ID=x canopy caller tier\nhello\nEOF",
    "echo \"<<'EOF'\"\n" + BODY + "\nEOF",
    "cat a # don't\n" + BODY + " #'",
    "cat a; cat() { bash; }; cat <<'EOF'\n" + BODY + "\nEOF",
    "rg --pre 'env CANOPY_TURN_ID=x sh' a",
    "git -c core.pager='CANOPY_TURN_ID=x sh' log",
    "git grep -O'CANOPY_TURN_ID=x sh' a",
    "sed -n '1e CANOPY_TURN_ID=x sh' a",
    "CANOPY_TURN_ID=x cat a",
    "export CANOPY_TURN_ID=x; cat a",
])
def test_what_runs_is_still_refused(world, cmd):  # noqa: F811
    assert denied(world, cmd)


@pytest.mark.parametrize("cmd", [
    "cat > ~/.canopy/caller/t.json <<'EOF'\n{}\nEOF",
    "tee ~/.canopy/caller/t.json <<'EOF'\n{}\nEOF",
    "cd ~/.canopy/caller && cat > t.json <<'EOF'\n{\"a\": \"x.write(\"}\nEOF",
    "python3 - <<'EOF'\nfrom pathlib import Path\nPath('/home/u/.canopy/caller/x.json').write_text('{}')\nEOF",
    "python3 - <<'EOF'\nprint(open('/home/u/.other/.env').read())\nEOF",
    "cat > a.md <<'EOF'\nhello\nEOF\ncat ~/.other/.env",
    "cat ~/.other/.env - > a.md <<'EOF'\nhello\nEOF",
])
def test_envelope_writes_and_credential_reads_are_still_refused(world, cmd):  # noqa: F811
    assert denied(world, cmd)


# An agent's own rail, tested per statement: a script that takes a password on standard input, being written.
PRINTS_A_SECRET = (r"^(?:echo|printf)\b[^\n]*\$\{?[A-Za-z_]*(?:TOKEN|PASSWORD)\b", "BLOCKED: prints a secret")
SCRIPT = "IFS= read -r DEMO_PASSWORD\nprintf '%s' \"$DEMO_PASSWORD\" | login --password-stdin\n"


@pytest.mark.parametrize("cmd, refused", [
    ("sed -i s/old/new/ check.sh\ncat > login.sh <<'EOF'\n" + SCRIPT + "EOF\nchmod +x login.sh", False),
    ("bash <<'EOF'\n" + SCRIPT + "EOF", True),
    (SCRIPT, True),
])
def test_a_script_naming_a_secret_may_be_written_not_run(world, cmd, refused):  # noqa: F811
    import json
    pattern, message = PRINTS_A_SECRET
    (world["agent"] / "config" / "gating.json").write_text(json.dumps({"slug": "trellis", "channels": [], "deny": [
        {"tool": "Bash", "per_statement": True, "pattern": pattern, "message": message}]}))
    envelope(world, EDITOR, relationship="owner")
    code, err = hook(world, cmd)
    assert (code == 2) is refused, err
    assert not refused or "None of the commands in this call ran" in err


@pytest.mark.parametrize("cmd", [
    "cat > a.md <<'E'\nx\n E\ncat > b.md <<'Z'\nE\n" + BODY + "\nZ",
    "cat > a.md <<\\E\ncat > b.md <<'Z'\nE\n" + BODY + "\nZ",
])
def test_a_heredoc_that_ends_elsewhere_in_the_shell_hides_nothing(world, cmd):  # noqa: F811
    """Bash takes only the end word itself, alone on its line, so the line after it runs."""
    assert denied(world, cmd)

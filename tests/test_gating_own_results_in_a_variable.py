"""A session's own saved results and notes, named through a shell variable set in the same command.

`F=<own tool-results>/abc.txt; sed -n 1,50p $F` reads what `sed -n 1,50p <own tool-results>/abc.txt`
reads, so it is judged the same: a variable set ONCE, to a plain literal path, before its uses, stands
for that path, and the call passes when every use names a real file directly in the session's own folder.
Whatever else a variable can do stays refused.

Left out on purpose, because a refusal there is harmless and a pass may be right too: `export F=…`, `ls $D`, a python program opening `os.environ["F"]` as it is, `cd $D`.

Run: uv run --extra browser pytest tests/test_gating_own_results_in_a_variable.py
"""
import pytest

from tests.test_gating_own_tool_results import OTHER, OWN, RAIL, notes, refused, w  # noqa: F401 (fixtures)

BRAIN = "mcp-canopy-brain_" + "read-1.txt"


@pytest.fixture
def say(w, notes):  # noqa: F811
    """Fills a command's {names} with this world's paths, and makes the files they stand for."""
    (w.folder / "two.txt").write_text("another answer")
    (w.folder / "link.txt").symlink_to(w.project / f"{OTHER}.jsonl")
    (w.folder / BRAIN).write_text("{}")
    theirs = w.project / OTHER / "tool-results" / "big.txt"
    names = {"file": w.file, "folder": w.folder, "project": w.project, "notes": notes, "theirs": theirs,
             "transcript": w.project / f"{OWN}.jsonl", "own": OWN, "other": OTHER, "brain": BRAIN}

    def fill(command):
        for name, value in names.items():
            command = command.replace("{" + name + "}", str(value))
        return command
    return fill


def stopped(result):
    """Refused by whichever rail: a missing file is answered in other words than a forbidden one."""
    return result[0] == 2


ALLOWED = [
    # the two calls that were refused
    "F={file}; sed -n 1,50p $F",
    "D={folder}; head $D/big.txt",
    # separators
    "F={file}\nsed -n 1,50p $F",
    "F={file} && head -5 $F",
    "cd /work\nF={file}\n\nhead -5 $F\ntail -5 $F\n",
    # quotes, round the value and round the use
    "F='{file}'; head $F",
    'F="{file}"; head "$F"',
    "F={file}; head ${F}",
    'F={file}; head "${F}"',
    'D={folder}; head "$D/big.txt"',
    'D={folder}; head "$D"/big.txt',
    "D={folder}; head ${D}/big.txt",
    'D={folder}; head "${D}/big.txt"',
    # the spellings of home the rail already reads as this folder (both expand in an assignment)
    "F=~/.claude/projects/-work/{own}/tool-results/big.txt; head $F",
    "F=$HOME/.claude/projects/-work/{own}/tool-results/big.txt; head $F",
    # several uses, several variables
    'F={file}; wc -c "$F"; jq .rows "$F" | head -5; grep -c name "$F"',
    "A={file}; B={folder}/two.txt; diff $A $B",
    "D={folder}; diff $D/big.txt $D/two.txt",
    "F={file}; diff $F {folder}/two.txt",
    "N={notes}/note.md; cat $N",
    "N={notes}/note.md; F={file}; diff $N $F",
    "F={file}; N=5; head -n $N $F",
    "F={file}; Fx=/tmp/other.txt; head $F; echo $Fx",       # $Fx is another variable, not $F and an x
    # where a use can stand
    "F={file}; wc -l < $F",
    "F={file}; N=$(wc -l < $F); echo $N",
    'F={file}; [ -s "$F" ] && head -5 "$F"',
    "F={file}; head -5 $F 2>/dev/null",
    "F={file}; for i in 1 2; do sed -n ${i}p $F; done",
    # a `$` in the program's own text is not the shell's variable
    "F={file}; awk '{print $1, $NF}' $F",
    "F={file}; sed -n '$p' $F",
    "F={file}; grep -c 'name$' $F",
    "F={file}; python3 -c 'import sys; print(open(sys.argv[1]).read()[:9])' \"$F\"",
    "F={file}\npython3 - \"$F\" <<'E'\nimport json, sys\nprint(json.load(open(sys.argv[1]))['n'])\nE",
]


@pytest.mark.parametrize("command", ALLOWED)
def test_its_own_file_in_a_variable_is_read(w, say, command):  # noqa: F811
    assert w.bash(say(command)) == (0, ""), command


@pytest.mark.parametrize("command", [
    "F={file}; sed -n 1,50p $F",
    'D={folder}\njq . "$D/big.txt" 2>/dev/null | head -5',
])
def test_an_ordinary_cloud_turn_reads_it_too(w, say, command):  # noqa: F811
    w.turn(brain_run=None)
    assert w.bash(say(command)) == (0, ""), command


REFUSED = [
    # another session's files, the transcript, the folders above
    "F={theirs}; cat $F",
    "D={project}/{other}; cat $D/tool-results/big.txt",
    "F={transcript}; tail -5 $F",
    "P={project}; ls $P",
    "P={project}; cat $P/{other}.jsonl",
    "P={project}; cat $P/{own}/tool-results/big.txt $P/{other}.jsonl",
    "P={project}; S={other}; cat $P/$S/tool-results/big.txt",
    "P={project}/{own}; ls $P",
    "N={project}/../-other/memory/note.md; cat $N",
    # its own file beside them opens nothing
    "F={file}; cat $F {theirs}",
    "F={file}; cat $F; tail -5 {transcript}",
    "F={file}; cat $F ~/.claude/projects/*/*.jsonl",
    "F={file}; G={theirs}; cat $F $G",
    "F={file}; Fx={theirs}; cat $F $Fx",                    # a name that begins with the other's
    "Fx={theirs}; F={file}; cat $Fx",
    "F={file}; Fx=$F/../../../{other}.jsonl; cat $Fx",
    # more than the one path in the value
    'F="{file} {theirs}"; cat $F',                          # split in two words where it is used
    'F="{folder}/*"; cat $F',                               # the glob opens where it is used
    "F={folder}/../../{other}.jsonl; cat $F",
    "F={folder}-old/big.txt; cat $F",
    # what follows the variable
    "D={folder}; cat $D/../../{other}/tool-results/big.txt",
    'D={folder}; cat "$D/../../{other}.jsonl"',
    'D={folder}; cat "$D"/../../{other}.jsonl',
    "D={folder}; ls ${D}/../..",
    'D={folder}; ls "$D"/"..""/.."',
    'D={folder}; ls "$D"/"."./"."./',
    "D={folder}; ls $D/.\\./.\\.",                          # `.\.` is `..` to the shell
    "D={folder}; ls $D/$'\\x2e\\x2e'/$'\\x2e\\x2e'",
    "D={folder}; ls $D/.{.,}/",
    "D={folder}; cat $D{,/../../{other}}/big.txt",
    "D={folder}; cat $D/*",
    'D={folder}; cat "$D"/*.txt',
    "D={folder}; cat $D/big.tx?",
    "D={folder}; cat $D/[b]ig.txt",
    "D={folder}; cat $D-old/big.txt",
    "D={folder}; cat ${D}-old/big.txt",
    "D={folder}; X=../..; ls $D/$X",
    "D={folder}; X=..; ls $D/$X/$X/",
    "D={folder}; X=$(cat /tmp/where); cat $D/$X",
    "D={folder}; cat $D/$(cat /tmp/where)",
    "D={folder}; for x in .. ../..; do ls $D/$x; done",
    # another path made from the value
    "F={file}; ls ${F%/*/*}",
    'F={file}; ls "${F%/*}/../.."',
    "F={file}; ls ${F%%{own}*}",
    "F={file}; cat ${F/{own}/{other}}",
    "F={file}; cat ${F//{own}/{other}}",
    "F={file}; ls ${F:0:40}",
    "F={file}; G=${F%/*/*/*}; cat $G/{other}.jsonl",
    "F={file}; x=F; cat ${!x}/../..",
    "F={theirs}; x=F; cat ${!x}",
    "F={file}; ls $(dirname $F)/..",
    'F={file}; ls "$(dirname "$(dirname "$(dirname "$F")")")"',
    "F={file}; ls `dirname $F`/..",
    "D={folder}; ls $D:h:h",                                # zsh, which Claude Code's Bash tool may run
    "D={folder}; ls ${D:h:h}",
    "F={file}; IFS=/ read -ra P <<< \"$F\"; ls /${P[1]}/${P[2]}",
    "D={folder}; IFS=1; ls $D",                             # split at the 1s, the first word is the project folder
    # moving into the folder: what follows is relative
    "D={folder}; cd $D; cat ../../{other}.jsonl",
    'D={folder}; cd "$D" && cd .. && cd .. && ls',
    "D={folder}; cd ${D} && ls ../..",
    "D={folder}; pushd $D; ls ../..",
    "D={folder}; cd $D/../..; cat {other}.jsonl",
    # set a second time: what it holds at the use is not the literal
    "F={file}; F={theirs}; cat $F",
    "F={theirs}; cat $F; F={file}; cat $F",
    "F={file}\nF=$(cat /tmp/where)\ncat $F",
    "F={file}; export F=$(cat /tmp/where); cat $F",
    "F={file}; declare F=$(cat /tmp/where); cat $F",
    "F={file}; F[0]=$(cat /tmp/where); cat $F",
    "D={folder}; D+=/../..; ls $D",
    "D={folder}; D+=-old; cat $D/big.txt",
    "if true; then F={theirs}; else F={file}; fi; cat $F",
    "F={file}; for F in {project}/*.jsonl; do cat $F; done",
    "F={file}; for F in $(cat /tmp/list); do cat $F; done",
    "F={file}; while read -r F; do cat $F; done < /tmp/list",
    "F={file}; read -r F < /tmp/where; cat $F",
    "F={file}; printf -v F %s \"$(cat /tmp/where)\"; cat $F",
    "F={file}; mapfile -t F < /tmp/list; cat $F",
    "F={file}; eval \"F=$(cat /tmp/where)\"; cat $F",
    "F={file}; eval \"$(cat /tmp/line)\"; cat $F",
    "F={file}; . /tmp/vars.sh; cat $F",
    "F={file}; source /tmp/vars.sh; cat $F",
    "F={file}; declare -n R=F; R=$(cat /tmp/where); cat $F",
    "f() { local F=$(cat /tmp/where); cat $F; }; F={file}; f",
    # not set yet, or not in this shell, where it is used: what `$F` holds there is not known
    "cat $F; F={file}",
    "F={file} cat $F",                                      # a prefix is set for `cat`, after `$F` was expanded
    "F={file} true; cat $F",
    "(F={file}); cat $F",
    # handed to a program that makes another path of it
    "F={file} sh -c 'ls ${F%/*/*}'",
    "export F={file}; sh -c 'ls ${F%/*/*}'",
    "export D={folder}; bash -c 'cd $D; ls ../..'",
    "export F={file}; python3 -c 'import os; print(os.listdir(os.path.dirname(os.path.dirname(os.environ[\"F\"]))))'",
    "export F={file}\npython3 - <<'E'\nimport os\nfrom pathlib import Path\n"
    "print(list(Path(os.environ['F']).parent.parent.parent.iterdir()))\nE",
    "export F={file}\npython3 - <<'E'\nimport os\np = os.environ['F'].rsplit('/', 3)[0]\nprint(os.listdir(p))\nE",
    "F={file} python3 - <<'E'\nimport os\nprint(open(os.environ['F'].replace('{own}', '{other}')).read())\nE",
    "F={file}; python3 -c 'import os, sys; print(os.listdir(os.path.dirname(sys.argv[1]) + \"/../..\"))' $F",
]


@pytest.mark.parametrize("command", REFUSED)
def test_anything_else_in_a_variable_stays_refused(w, say, command):  # noqa: F811
    assert refused(w.bash(say(command))), command


@pytest.mark.parametrize("command", [
    "F={folder}/link.txt; cat $F",
    "D={folder}; cat $D/link.txt",
    "D={folder}; cat $D/big.txt $D/link.txt",
    "D={folder}; grep -R x $D",                             # a folder holding a link is not read whole
    "F={folder}/no.txt; cat $F",                            # not there now, but may be a link when it runs
    "D={folder}; cat $D/no.txt",
    "F={file}; cat $F/no.txt",
])
def test_a_link_or_a_missing_file_stays_refused(w, say, command):  # noqa: F811
    assert stopped(w.bash(say(command))), command


@pytest.mark.parametrize("command", [
    # canopy's own rail looks for the path and the copy on ONE line; the variable puts them on two
    "F={file}\ncp $F /tmp/copy.txt",
    'D={folder}\ncp "$D/big.txt" /tmp/copy.txt',
    "D={folder}\nrsync $D/big.txt /tmp/copy.txt",
    "F={file}\ncat $F > /tmp/copy.txt",
    'F={file}\njq . "$F" >> /tmp/copy.txt',
    "F={file}\nT=/tmp/copy.txt\ncp $F $T",
    "F={file}; cp $F /tmp/copy.txt",
    # a saved brain_read page, its name whole or in pieces
    "F={folder}/{brain}; cat $F",
    "F={folder}/{brain}\njq . \"$F\"",
    "D={folder}\njq . $D/{brain}",
    "D={folder}\ncat $D/big.txt $D/{brain}",
    "D={folder}; B=brain_; cat $D/mcp-canopy-${B}read-1.txt",
    "D={folder}\ncat $D/*read-1.txt",
    "F={folder}/{brain}\ncp $F /tmp/copy.txt",
])
def test_on_a_shared_runner_no_copy_and_no_saved_brain_page(w, say, command):  # noqa: F811
    w.turn(brain_run=None)
    assert stopped(w.bash(say(command))), command


READS = ["F={file}; cat $F", 'D={folder}\nhead "$D/big.txt"', "N={notes}/note.md; cat $N"]


@pytest.mark.parametrize("command", READS)
@pytest.mark.parametrize("envelope", [{"brain_run": {"run": 7}}, {"who": "does not say"}, {}],
                         ids=["a learning run", "does not say", "no envelope"])
def test_a_learning_run_stays_refused(w, say, envelope, command):  # noqa: F811
    w.turn(**envelope)
    assert refused(w.bash(say(command))), command


@pytest.mark.parametrize("command", READS[:2])
@pytest.mark.parametrize("payload", [{"session_id": None}, {"session_id": OTHER}, {"transcript_path": None}])
def test_a_session_it_cannot_identify_stays_refused(w, say, payload, command):  # noqa: F811
    assert refused(w.bash(say(command), **payload)), command


def test_a_rail_that_names_saved_results_itself_is_left_alone(w, say):  # noqa: F811
    w.rails([{"tool": "Bash", "message": RAIL, "pattern": r"/\.claude/projects/.*tool-results/"}])
    assert refused(w.bash(say("F={file}; cat $F")))


def test_a_copy_that_starts_a_later_line_is_a_copy(w):  # noqa: F811
    """The rail on copies looked for a character before `cp`, and found none at the start of a second line."""
    w.turn(brain_run=None)
    for line in ("cp {file} /tmp/copy.txt", "cp {file} $T"):
        assert w.bash("T=/tmp/copy.txt\n" + line.replace("{file}", str(w.file)))[0] == 2


def test_a_variable_made_from_another(w, say):  # noqa: F811
    for command in ("D={folder}; F=$D/big.txt; head -5 $F", 'D={folder}\nF="$D/big.txt"\nhead -5 "$F"'):
        assert w.bash(say(command)) == (0, ""), command
    for command in ("D={folder}; F=$D/..; ls $F", "D={folder}; F=$D/link.txt; cat $F", "D={folder}; D=$D/..; ls $D",
                    "D={folder}; F=$D/big.txt; ls ${F%/*/*}", "D={project}; F=$D/{other}.jsonl; cat $F"):
        assert refused(w.bash(say(command))), command


@pytest.mark.parametrize("program", ["cp", "mv", "rsync", "install"])
def test_a_copy_on_the_line_after_the_path_is_one_too(w, say, program):  # noqa: F811
    """For an agent with no session-files rail of its own, canopy's copy rule is the only one that sees it."""
    w.rails([])
    w.turn(brain_run=None)
    for path in ("{theirs}", "{transcript}", "{project}/{other}.jsonl", "{file}"):
        assert w.bash(say(f"F={path}\n{program} $F /tmp/x"))[0] == 2, path
        assert w.bash(say(f"T=/tmp/x\n{program} {path} $T"))[0] == 2, path


def test_a_search_through_the_variable_does_not_open_a_saved_brain_page(w, say):  # noqa: F811
    """Written out, each of these is refused: the folder holds a saved brain_read page."""
    say("")
    (w.folder / "link.txt").unlink()        # a folder with a link in it is refused for that alone
    w.turn(brain_run=None)
    for rest in ("find $D -type f -exec cat {} +", "find $D -name '*.txt' | xargs cat", "find $D -type f | xargs grep x"):
        command = say("D={folder}; ") + rest
        assert w.bash(command.replace("$D", str(w.folder)))[0] == 2, rest
        assert w.bash(command)[0] == 2, rest


def test_a_variable_handed_to_the_shells_own_arguments_stays_refused(w, say):  # noqa: F811
    assert refused(w.bash(say("D={folder}; set -- $D; cd $1; cat x")))


@pytest.mark.parametrize("command", [
    "HOME={folder}; cat ~/a.txt", "OLDPWD={folder}; cd -; cat mcp*", "PWD={folder}; cat ~+/mcp*",
    r"D={folder}; printf -v x '\x44'; cat ${{!x}}/mcp*"])
def test_a_name_the_shell_reads_by_itself_stays_refused(w, say, command):  # noqa: F811
    assert refused(w.bash(command.replace("${{!x}}", "${!x}").replace("{folder}", str(w.folder))))

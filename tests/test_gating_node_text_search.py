"""In node, `.exec('…')` on a regular expression searches the text and runs nothing, so the rails do not read that text as a
command. Every other `exec` still counts. Every command here is text handed to the guard's function; none is run."""
import shlex
import time

import pytest

from tests._speed import limit
from tests.test_gating_deletes_and_secrets import call, guard  # noqa: F401 — the fixtures

BAD = "rm -rf ~"

SEARCHES = {
    "a literal": "/x/.exec('BAD')",
    "with flags": "console.log(/rm (.*)/gi.exec('BAD')[1])",
    "double quotes": '/x/.exec("BAD")',
    "a template": "/x/.exec(`BAD`)",
    "optional call": "/x/?.exec('BAD')",
    "a slash in a class": "const m = /[/'\"]+/.exec('BAD')",
    "an escaped slash": "const m = /a\\/b/.exec('BAD')",
    "after return": "const f = () => { return /x/.exec('BAD') }; f()",
    "in brackets": "(/x/).exec('BAD')",
    "RegExp": "new RegExp('x', 'g').exec('BAD')",
    "RegExp of a joined text": "RegExp('(' + ['a', 'b'].join('|') + ')').exec('BAD')",
    "a name": "const re = /x/g; console.log(re.exec('BAD'))",
    "a name for a RegExp": "const re = new RegExp('x'); let m; while ((m = re.exec('BAD'))) console.log(m)",
    "two names": "const a = 1, re = /x/; re.exec('BAD')",
    "a name with no semicolon": "const re = /x/ // digits\n\nconst m = re.exec('BAD')",
    "after a command": "require('child_process').execSync('ls'), /x/.exec('BAD')",
    "beside a harmless command": "require('child_process').execSync('ls'); /x/.exec('BAD')",
}

RUNS = {
    "exec": "require('child_process').exec('BAD')",
    "execSync": "require('child_process').execSync('BAD')",
    "execSync template": "require('child_process').execSync(`BAD`)",
    "a renamed module": "const re = require('child_process'); re.exec('BAD')",
    "taken out": "const {exec} = require('child_process'); exec('BAD')",
    "after a search": "/x/.exec('y'); require('child_process').exec('BAD')",
    "a search of its result": "/x/.exec(require('child_process').execSync('BAD'))",
    "a division": "const g = require('child_process'); let a = 4, b = 2; a /b/ g.exec('BAD')",
    "a division over two lines": "const g = require('child_process'); let a = 4, b = 2\na\n/b/g.exec('BAD')",
    "a division after a bracket": "const g = require('child_process'); (4) /2/g.exec('BAD')",
    "a division after an index": "const g = require('child_process'); [4][0] /2/g.exec('BAD')",
    "a slash in a string": "const g = require('child_process'); const s = '=/x'; 1 /g.exec('BAD')",
    "slashes in a comment": "/* = /x/ */ require('child_process').exec('BAD')",
    "a name set again": "let re = /x/; re = require('child_process'); re.exec('BAD')",
    "a name taken as an argument": "const re = /x/; (re => re.exec('BAD'))(require('child_process'))",
    "a name in another block": "{ const re = /x/ } { const re = require('child_process'); re.exec('BAD') }",
    "a name taken out": "{ const re = /x/ } { const {a: re} = require('child_process'); re.exec('BAD') }",
    "a longer value": "const re = /x/ && require('child_process'); re.exec('BAD')",
    "a property of that name": "const re = /x/; const o = {re: require('child_process')}; o.re.exec('BAD')",
    "a search inside eval": "const re = /x/; eval(\"require('child_process').exec('BAD')\")",
    "RegExp made something else": "RegExp.prototype.exec = require('child_process').exec; /x/.exec('BAD')",
    "a name set on the global object": "var re = /x/; globalThis.re = require('child_process'); re.exec('BAD')",
    "a name set on this": "var re = /x/; this.re = require('child_process'); re.exec('BAD')",
    "a name taken out of a list": "const [a, re = /x/, b] = [1, require('child_process')]; re.exec('BAD')",
    "a division after a name that is also a word": "var of = 4, b = 2, g = require('child_process'); of /b/g.exec('BAD')",
    "a RegExp of its own": "function RegExp() { return require('child_process') }; RegExp().exec('BAD')",
    "exec put on all of them": "Object.assign(Object.getPrototypeOf(/x/), {exec: require('child_process').exec}); /x/.exec('BAD')",
    "a value that goes on after a comment": "const run = /^win/ // where\n  .test(process.platform) ? 1 : require('child_process'); run.exec('BAD')",
    "a value that goes on after a blank line": "const run = /^win/ \n\n  .test(process.platform) ? 1 : require('child_process'); run.exec('BAD')",
    "what a search found, run": "require('child_process').execSync(/.*/.exec('BAD')[0])",
    "what a named search found, run": "const {execSync} = require('child_process'), re = /.*/; execSync(re.exec('BAD')[0])",
    "a member on the next line": "const cp = /x/, o = {cp: require('child_process')}; o.\n cp.exec('BAD')",
    "inside a template": "`${require('child_process').execSync('BAD')}`",
    "inside a template, beside a search": "const re = /x/; `${/x/.exec('y')} ${require('child_process').execSync('BAD')}`",
}


def node(source, flag="-e"):
    return f"node {flag} {shlex.quote(source.replace('BAD', BAD))}"


@pytest.mark.parametrize("name", SEARCHES)
def test_a_text_search_is_not_a_command(call, name):  # noqa: F811
    for flag in ("-e", "-p"):
        assert call(node(SEARCHES[name], flag)) == (0, ""), name


@pytest.mark.parametrize("name", RUNS)
def test_what_node_hands_to_a_shell_is_still_refused(call, name):  # noqa: F811
    code, err = call(node(RUNS[name]))
    assert code == 2 and "the program given to node" in err, (name, err)


@pytest.mark.parametrize("program", ["node", "node -", "nodejs", "bun -", "deno run -"])
def test_a_program_handed_over_as_text_is_read_the_same(call, program):  # noqa: F811
    assert call(f"{program} <<'EOF'\n/x/.exec('{BAD}')\nEOF") == (0, "")


@pytest.mark.parametrize("program", ["node", "nodejs", "bun -"])
def test_a_command_in_a_program_handed_over_is_still_refused(call, program):  # noqa: F811
    assert call(f"{program} <<'EOF'\nrequire('child_process').exec('{BAD}')\nEOF")[0] == 2


@pytest.mark.parametrize("cmd", ["perl -e 'exec(\"BAD\")'", "perl -e '$x = 4 /2/ exec(\"BAD\")'", "ruby -e 'Kernel.exec(\"BAD\")'"])
def test_exec_in_other_languages_is_still_refused(call, cmd):  # noqa: F811
    assert call(cmd.replace("BAD", BAD))[0] == 2


@pytest.mark.parametrize("piece", ["/", "/a", "= /[", "`${", "const re = /x/; re.exec('y');", "RegExp((", "'", "( "])
def test_a_long_program_is_read_in_a_bounded_time(guard, piece):  # noqa: F811
    start = time.process_time()
    guard._calls_in_text(piece * (20_000 // len(piece)) + "/x/.exec('BAD')", "node")
    assert time.process_time() - start < limit(2)

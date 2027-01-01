"""What Claude sees of a command that printed more than one answer shows.

Claude Code answers a Bash call of over 30,000 characters with its first 2 KB and the name of the file it saved the rest
in, so the agent asks again. Here the answer is the first part, up to PART, and the command that reads the
rest. Of an output longer than two parts the preview stays (seldom is all of it wanted), with the ranges of lines that fit.

`credential_guard.py` calls this, after it hid what is secret: it is the one hook that replaces a Bash result. A second
hook doing so would race it, and could put the secret back. Only for a call that succeeded: Claude Code replaces no other.
`BASH_MAX_OUTPUT_LENGTH` does not change that limit (tried on Claude Code 2.1.358).
"""
from __future__ import annotations  # hooks run under macOS's system python 3.9

import os
import shlex

#: What is shown at once. Under Claude Code's 30,000, with room for the note.
PART = 27_000
#: A larger file is not read. Claude Code waits for this hook only so long; past that it shows the result with no secret hidden.
READ_MAX = 1_000_000
RANGES_NAMED = 6


def _size(text: str) -> int:
    """Its length as Claude Code counts it, in UTF-16 units."""
    return len(text) if text.isascii() else len(text.encode("utf-16-le", "surrogatepass")) // 2


def parts(lines: list[str]) -> list[tuple[int, int, int]]:
    """(first line, last line, characters) of each part, up to one more than are named."""
    out: list[tuple[int, int, int]] = []
    for n, line in enumerate(lines, 1):
        size = _size(line)
        if out and out[-1][2] + size <= PART:
            out[-1] = (out[-1][0], n, out[-1][2] + size)
        elif len(out) > RANGES_NAMED:
            break
        else:
            out.append((n, n, size))
    return out


def _binary(text: str) -> bool:
    return "\0" in text or text.count("\ufffd") > len(text) // 10


def fit(result, hide=lambda text: text) -> dict:
    """The fields of the hook's answer for this Bash result, or {} to leave it be."""
    path = result.get("persistedOutputPath") if isinstance(result, dict) else None
    if (not isinstance(path, str) or result.get("isImage") or os.path.basename(os.path.dirname(path)) != "tool-results"
            or os.path.getsize(path) > READ_MAX):
        return {}
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        text = fh.read()
    if not text or _binary(text):
        return {}
    text = hide(text)
    lines = text.split("\n")  # as sed counts them, which str.splitlines does not
    lines = [line + "\n" for line in lines[:-1]] + lines[-1:] * bool(lines[-1])
    ranges, total = parts(lines), _size(text)
    longest, where = max(((_size(line), -n) for n, line in enumerate(lines, 1) if len(line) > PART // 2), default=(0, 0))
    kb, name = f"{total // 1000} KB", shlex.quote(path)
    if longest > PART:
        return {"additionalContext": f"[canopy] That output is {kb}, and its line {-where} alone is {longest} characters, more than "
                                     f"one answer shows. Take the fields you need with jq or python from {name}. "
                                     "`grep` and `head` would return that line whole."}
    if total <= 2 * PART:
        _, last, _ = ranges[0]
        reads = "; ".join(f"sed -n '{a},{b}p' {name}" for a, b, _ in ranges[1:])
        if not reads:  # what was hidden made it fit
            note = ""
        else:
            note = (f"[canopy: cut here, after line {last} of {len(lines)}: the output is {kb}, more than one answer shows. "
                    f"If you need the rest: {reads}]")
        shown = "".join(lines[:last])
        new = {k: v for k, v in result.items() if k not in ("persistedOutputPath", "persistedOutputSize")}
        return {"updatedToolOutput": {**new, "stdout": shown + ("" if shown.endswith("\n") else "\n") * bool(note) + note}}
    named = ", ".join(f"{a}-{b}" for a, b, _ in ranges[:RANGES_NAMED])
    more = " and so on" if len(ranges) > RANGES_NAMED else ""
    return {"additionalContext": f"[canopy] That output is {kb} in {len(lines)} lines, more than one answer shows. Find the lines you "
                                 f"need with `grep -n` in {name}, or read parts that each fit one answer, several calls at once: "
                                 f"`sed -n '<first>,<last>p'` of lines {named}{more}."}

"""How a Stop hook sends a finished reply back: its words, and in front of them which check it is.

Claude Code writes the words after "Stop hook feedback:" in the transcript. canopy-web marks the reply and drops the
words (they can quote it), but keeps the code, if it stands at the very start: `[canopy-check: open-pr] …`. Anywhere
else it is taken for a quote. A code is lower case letters, digits and hyphens, at most 32, never anything read from
the session; up to twelve, with a space between, when one answer is about several things.
canopy-web keeps only codes it knows (`KNOWN_CHECKS` in its canopy_transcript/noise.py) and shows "other" for the rest:
add a new one there too.
`tests/test_stop_check_codes.py` holds every Stop hook of the plugin to it. Stdlib only.
"""


def send_back(reason: str, *codes: str) -> dict:
    return {"decision": "block", "reason": f"[canopy-check: {' '.join(codes)}] {reason}"}

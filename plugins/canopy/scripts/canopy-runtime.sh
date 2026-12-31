#!/bin/bash
# canopy-runtime.sh — print the canopy Python-runtime root on stdout.
#
# THE single resolver every canopy skill uses to find the runtime (the
# directory holding pyproject.toml + src/orchestrator + scripts/ddd etc.).
# Skills then run either:
#   uv run --project "$CANOPY_ROOT" canopy <subcommand> ...
#   (cd "$CANOPY_ROOT" && uv run python -m scripts.ddd.<module> ...)
#
# Resolution ladder (first hit wins):
#   0. $CANOPY_RUNTIME_ROOT           — explicit dev override
#   1. <plugin-root>/runtime          — the bundled copy the updaters sync into
#                                       the version-keyed cache. This is the
#                                       normal production path: the runtime is
#                                       version-locked to the installed plugin
#                                       BY CONSTRUCTION (same rsync, same SHA).
#   2. ~/.claude/plugins/marketplaces/canopy — the full repo clone that is the
#                                       update channel; covers a fresh native
#                                       install whose cache predates the
#                                       runtime bundle (the session-start
#                                       auto-updater repairs that on next start).
#   3. dev checkouts                  — last, deliberately: an edited checkout
#                                       must NOT silently shadow the installed
#                                       version. For dev, set CANOPY_RUNTIME_ROOT
#                                       or `uv run` from your worktree directly.
#
# A runtime this user cannot write (a cloud turn run as its agent's own Linux user gets
# the plugins read-only) is copied once under ~/.cache/canopy/runtime and THAT is printed:
# `uv run --project` writes uv.lock, .venv and src/*.egg-info into the project it runs.
#
# Prints one absolute path and exits 0, or prints an error to stderr and
# exits 1. No other output — callers do CANOPY_ROOT="$(bash <this script>)".
#
# --git: return the first candidate that is ALSO a git checkout (the bundled
# cache runtime is an rsync, no .git). For the rare consumer that needs canopy's
# git history (e.g. session-review cross-referencing recent canopy commits) —
# resolves to the marketplace clone or a dev checkout, never the cache bundle.
set -u

NEED_GIT=0
[ "${1:-}" = "--git" ] && NEED_GIT=1

# A candidate must also CARRY every [tool.uv.sources] editable path dep its own
# pyproject.toml declares. The bundled runtime is an rsync of the path list in
# .claude-plugin/runtime.json; when a new path dep lands in pyproject.toml without a
# matching manifest entry, the bundle still satisfies every shape check above but
# `uv run --project` dies at resolve time on
#     error: Distribution not found at: file:///.../runtime/packages/<pkg>
# — an opaque failure with no mention of the bundle. Skipping such a candidate lets the
# ladder fall through to the marketplace clone, so a mis-bundled cache degrades to a
# working runtime instead of taking every consumer down. (The breakage: a package
# becomes a path dep while runtime.json still lists only src/scripts/evals/pyproject.toml,
# which kills every agent's bin/* and every skill that runs
# `uv run --project "$CANOPY_ROOT"`.)
_path_deps_ok() {
  local root="$1" dep
  while IFS= read -r dep; do
    [ -n "$dep" ] || continue
    [ -e "$root/$dep" ] || return 1
  done <<PATHDEPS
$(sed -n '/^\[tool\.uv\.sources\]/,/^\[/p' "$root/pyproject.toml" 2>/dev/null \
    | sed -n 's/.*path[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p')
PATHDEPS
  return 0
}

_ok() {
  [ -f "$1/pyproject.toml" ] && [ -d "$1/src/orchestrator" ] && [ -d "$1/scripts/ddd" ] || return 1
  _path_deps_ok "$1" || return 1
  [ "$NEED_GIT" = "1" ] && [ ! -e "$1/.git" ] && return 1
  return 0
}

# Say in a git checkout's own git folder that it was handed out for real work, so canopy run from it
# is never in trial by default (src/orchestrator/trial.py). Not when a trial asked. True when said, or
# when there is nothing to say: only a checkout can be in trial.
_hand_out() {
  local git="$1/.git"
  case "${CANOPY_TRIAL:-}" in ""|0|off|no|false) ;; *) return 0 ;; esac
  [ -e "$git" ] || return 0
  if [ -f "$git" ]; then
    git="$(sed -n 's/^gitdir: *//p' "$git")"
    case "$git" in /*) ;; *) git="$1/$git" ;; esac
  fi
  [ -e "$git/canopy-runtime-handed-out" ] || (: > "$git/canopy-runtime-handed-out") 2>/dev/null
}

# Print $1, or a private writable copy of it when this user cannot write there. The copy is
# keyed by the plugin's version and the runtime's mtime, and appears whole (mv) or not at all.
_usable() {
  local src="$1" base key dest tmp
  if [ -w "$src" ] && _hand_out "$src"; then echo "$src"; return 0; fi
  base="${XDG_CACHE_HOME:-$HOME/.cache}/canopy/runtime"
  key="$(basename "$(dirname "$src")")-$(stat -c %Y "$src" 2>/dev/null || stat -f %m "$src" 2>/dev/null)"
  dest="$base/$key"
  if ! _ok "$dest"; then
    tmp="$base/.$key.$$"
    if mkdir -p "$tmp" 2>/dev/null \
        && (cd "$src" && tar --exclude=.git --exclude=.venv --exclude='*.egg-info' -cf - .) \
           | (cd "$tmp" && tar -xf -) 2>/dev/null \
        && chmod -R u+rwX "$tmp"; then
      # Another session may have made it meanwhile; `mv` onto a folder would nest ours in it.
      [ -e "$dest" ] || mv "$tmp" "$dest" 2>/dev/null
    fi
    rm -rf "$tmp"
  fi
  # No copy to be had: the read-only one still serves whoever only reads it.
  if _ok "$dest"; then echo "$dest"; else echo "$src"; fi
}

if [ -n "${CANOPY_RUNTIME_ROOT:-}" ]; then
  if _ok "$CANOPY_RUNTIME_ROOT"; then
    _hand_out "$CANOPY_RUNTIME_ROOT"
    echo "$CANOPY_RUNTIME_ROOT"
    exit 0
  fi
  echo "ERROR: CANOPY_RUNTIME_ROOT=$CANOPY_RUNTIME_ROOT is set but is not a canopy runtime root" >&2
  exit 1
fi

# $0 lives at <plugin-root>/scripts/canopy-runtime.sh — works identically from
# the cache, the marketplace clone, or a checkout's plugins/canopy/.
PLUGIN_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# If this script's copy lives inside a repo checkout (<repo>/plugins/canopy/),
# the containing repo IS the matching runtime — running a checkout's copy
# explicitly means "use that checkout". From the cache this resolves to
# cache/<name>/<name>/ (no pyproject.toml) and is skipped.
CONTAINING_REPO="$(cd "$PLUGIN_ROOT/../.." 2>/dev/null && pwd)"

for CAND in \
  "$PLUGIN_ROOT/runtime" \
  "${CONTAINING_REPO:-/nonexistent}" \
  "$HOME/.claude/plugins/marketplaces/canopy" \
  "$HOME/emdash-projects/canopy" \
  "$HOME/emdash/repositories/canopy"; do
  if _ok "$CAND"; then
    if [ "$NEED_GIT" = "1" ]; then _hand_out "$CAND"; echo "$CAND"; else _usable "$CAND"; fi
    exit 0
  fi
done

echo "ERROR: canopy runtime not found (no <plugin>/runtime bundle, marketplace clone, or dev checkout). Run /canopy:update to sync it." >&2
exit 1

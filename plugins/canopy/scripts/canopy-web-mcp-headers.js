#!/usr/bin/env node
// headersHelper for the canopy-web remote MCP server.
//
// Claude Code runs this at MCP connect time and reads a JSON object of header
// key/value pairs from stdout (10s timeout). We emit the bearer auth header from
// the per-user PAT that `/canopy:canopy-web-pat-mint` writes to
// ~/.claude/canopy/workbench-token — so there is no env var to export and no token
// in any config file. Re-minting rotates the token automatically (this runs fresh
// on each connect).
//
// WHY THIS IS JAVASCRIPT AND NOT THE .sh IT REPLACES
// --------------------------------------------------
// `headersHelper` is ONE string for every platform, so a .cmd sibling cannot help.
// Claude Code spawns it through the platform shell, and cmd.exe cannot execute a
// .sh — it returns EMPTY with EXIT 0. That is the worst possible failure shape:
// no error, no output, indistinguishable from success.
//
// What the user sees is three steps removed from the cause. No auth header is sent,
// so canopy-web returns 401; Claude Code falls back to OAuth discovery and dynamic
// client registration, which fails when the server does not serve it, and the connection dies
// with "Dynamic Client Registration rejected (HTTP 404)". The same file
// under Git Bash emits the header correctly, which is exactly why it looks fine to
// anyone testing it by hand.
//
// NO TOKEN IS NOW A WORKING STATE, NOT A FAILURE.
// canopy-web serves the MCP OAuth flow, so when this helper emits no header the 401
// leads Claude Code to a browser sign-in on canopy-web, and the person is connected
// as themselves. The token sources below still come first, because every one of them
// is a session with NO person at a browser — a confined caller's session, an agent's
// own turn, a headless runner — or an operator who minted a token on purpose.
//
// Node is guaranteed present, because Claude Code itself runs on it.
//
// ESM, not CommonJS: plugins/canopy/scripts/package.json declares "type": "module",
// so a `.js` here IS an ES module and `require` is not defined in it.

import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

// A CONFINED session — a caller's, not the agent owner's — must never reach canopy
// with the owner's PAT. The runner leaves the session's own credential (a caller
// token, `cct_…`, which canopy runs as the caller and scopes to their read mode or host site)
// in the session's profile, found either from CANOPY_PROFILE (a runner that spawns
// claude itself) or from the `emdash-cx-<task>-<suffix>` directory emdash starts
// the session in. A confined session with no token gets an invalid header: the
// server refuses it, which is correct — the PAT would not be.
const CONFINED_NO_TOKEN = { Authorization: "Bearer cct_missing-confined-session-token" };

function readProfile(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

function confinedProfile() {
  if (process.env.CANOPY_PROFILE) {
    return { confined: true, profile: readProfile(process.env.CANOPY_PROFILE) };
  }
  // The task name first: Claude Code runs this helper from the PLUGIN's directory,
  // so the cwd never names the session's worktree, while EMDASH_TASK_NAME (exported
  // by emdash, not secret-looking) does arrive. Then any component of the working
  // directory, for a helper run by hand from the worktree or a subdirectory of it.
  const names = [];
  const task = (process.env.EMDASH_TASK_NAME || "").trim();
  if (task.startsWith("cx-")) names.push(task);
  for (const p of process.cwd().split(path.sep)) {
    if (!p.startsWith("emdash-cx-")) continue;
    const leaf = p.slice("emdash-".length);                 // cx-<subject>-<disc>-<suffix>
    // emdash appends a random `-<suffix>` to the task name; try with and without it.
    names.push(leaf, leaf.replace(/-[a-z0-9]+$/, ""));
  }
  if (names.length === 0) return { confined: false, profile: null };
  const root = path.join(os.homedir(), ".canopy", "profiles");
  for (const name of names) {
    if (!/^cx-[a-z0-9-]{1,200}$/.test(name)) continue;
    const p = readProfile(path.join(root, `${name}.json`));
    if (p) return { confined: true, profile: p };
  }
  return { confined: true, profile: null };
}

// ARCHIVE / MARKETPLACE MODE (`--archive`). `/canopy:setup` registers the
// person's agent catalog (`canopy-agents`, `/plugins/marketplace.json`) in USER
// settings with this helper as its `headersHelper`, so the catalog fetch (and any
// archive download on that origin) carries the person's own canopy-web token. Claude Code runs it from
// the config dir (~/.claude), in the background, for the PERSON — never for a confined
// caller, an agent turn, or a chat. So this mode skips every session-scoped source
// (confined profile, scoped caller token, agent PAT, chat key) and answers with the
// person's token alone: $CANOPY_WEB_PAT, else the workbench-token file, which an agent's
// session never reads (`agentSession`), run by hand or not. No token →
// `{}` (the fetch 401s and setup tells the person to sign in), never a crash.
if (process.argv.includes("--archive")) {
  let out = {};
  try {
    let token = (process.env.CANOPY_WEB_PAT || "").trim();
    if (!token && !agentSession()) {
      const tokenFile =
        process.env.CANOPY_WORKBENCH_TOKEN ||
        path.join(os.homedir(), ".claude", "canopy", "workbench-token");
      token = fs.readFileSync(tokenFile, "utf8").trim();
    }
    if (token) out = { Authorization: `Bearer ${token}` };
  } catch {
    out = {};
  }
  process.stdout.write(JSON.stringify(out));
  process.exit(0);
}

const { confined, profile } = confinedProfile();
if (confined) {
  const token = profile && typeof profile.mcp_token === "string" ? profile.mcp_token : "";
  process.stdout.write(JSON.stringify(token ? { Authorization: `Bearer ${token}` } : CONFINED_NO_TOKEN));
  process.exit(0);
}

// A COLLEAGUE'S FULL-PROFILE session (who-is-asking): the
// agent's whole profile, asked by someone who is not its owner, an admin or canopy
// (a `full:` rule, an editor). It is not confined, but its canopy tools must run as
// the ASKER — with the box's PAT they read every other conversation as the box's
// owner. The runner leaves the asker's caller token where this helper can look
// without a secret-looking variable (Claude Code strips those from this environment):
//   cloud:  ~/.canopy/scoped/turn/<CANOPY_SCOPED_TURN>.token   (a turn id, not a secret)
//   laptop: ~/.canopy/scoped/task/<emdash task>.token, the task read off the
//           session's worktree path the way the chat key is found below.
// Once a scoped session is identified the helper NEVER falls back to a PAT: on the
// cloud the variable alone makes it scoped, so a missing file sends an invalid
// header, which the server refuses — correct, where the box's PAT would not be.
const SCOPED_ROOT = path.join(os.homedir(), ".canopy", "scoped");

function scopedSession() {
  const turn = (process.env.CANOPY_SCOPED_TURN || "").trim();
  if (turn) {
    if (!/^[0-9a-fA-F-]{8,64}$/.test(turn)) return { scoped: true, token: "" };
    return { scoped: true, token: readScoped(path.join(SCOPED_ROOT, "turn", `${turn}.token`)) };
  }
  // The task name first (Claude Code runs this from the plugin root, so the cwd
  // below only matches when the helper is run by hand from the worktree).
  const task = (process.env.EMDASH_TASK_NAME || "").trim();
  if (task && /^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$/.test(task)) {
    const token = readScoped(path.join(SCOPED_ROOT, "task", `${task}.token`));
    if (token) return { scoped: true, token };
  }
  const worktrees = path.join(os.homedir(), "emdash", "worktrees") + path.sep;
  const cwd = process.cwd() + path.sep;
  if (!cwd.startsWith(worktrees)) return { scoped: false, token: "" };
  for (const part of cwd.slice(worktrees.length).split(path.sep).filter(Boolean)) {
    for (const name of [part, part.startsWith("emdash-") ? part.slice("emdash-".length) : ""]) {
      for (const cand of [name, name.replace(/-[0-9a-z]+$/, "")]) {
        if (!cand || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$/.test(cand)) continue;
        const token = readScoped(path.join(SCOPED_ROOT, "task", `${cand}.token`));
        if (token) return { scoped: true, token };
      }
    }
  }
  return { scoped: false, token: "" };
}

function readScoped(file) {
  try {
    const token = fs.readFileSync(file, "utf8").trim();
    return token.startsWith("cct_") ? token : "";
  } catch {
    return "";
  }
}

const scoped = scopedSession();
if (scoped.scoped && !scoped.token) {
  process.stdout.write(JSON.stringify(CONFINED_NO_TOKEN));
  process.exit(0);
}

// WHO this session is, in the same order the canopy CLI resolves it
// (src/orchestrator/canopy_web.py::resolve_token): CANOPY_WEB_PAT, then the
// agent's OWN PAT from ~/.<slug>/.env, and only then the operator's
// workbench-token file.
//
// Reading the file alone is not enough. A headless cloud runner has no such file by
// design, so it would send no header, canopy-web would 401, and Claude Code would go
// looking for OAuth metadata at the ORIGIN — where connect-labs, sharing the domain,
// answers with its own: "Protected resource https://labs.connect.dimagi.com/mcp/
// does not match expected". On a laptop the same gap would be silent the other way
// round: every agent's MCP calls would run as the operator.

// HOW CLAUDE CODE ACTUALLY RUNS THIS: from
// the PLUGIN's own directory, not the session's, and with secret-looking variables
// stripped from its environment — CANOPY_WEB_PAT does not arrive, while a plain
// variable like HAL_GMAIL_ACCOUNT does. So neither the env PAT nor the walk-up
// below can identify an agent session here. CANOPY_AGENT can: a slug is not a
// secret, so it survives, and the PAT is then read from that agent's own file.
// The cloud runner sets it for every agent turn. (The other two legs still serve
// anything that runs this helper directly, as the canopy CLI's rules do.)
//
// WHICH FILE: a runner that keeps secrets off disk writes each turn's env to a
// tmpfs file and names it in CANOPY_AGENT_ENV_FILE (a path, not a secret, so it
// survives the stripping). It is read FIRST, when the turn is this slug's
// (CANOPY_AGENT_SLUG / CANOPY_AGENT unset or equal) and the file exists; else the
// legacy ~/.<slug>/.env. Same rule as src/orchestrator/agent_env_file.py.
function agentEnvFile(slug) {
  const turnFile = (process.env.CANOPY_AGENT_ENV_FILE || "").trim();
  if (turnFile) {
    const owner = (process.env.CANOPY_AGENT_SLUG || process.env.CANOPY_AGENT || "").trim().toLowerCase();
    if (!owner || owner === slug.toLowerCase()) {
      try {
        if (fs.statSync(turnFile).isFile()) return turnFile;
      } catch {
        // missing: the legacy path below
      }
    }
  }
  return path.join(os.homedir(), `.${slug}`, ".env");
}

function slugEnvPat(slug) {
  if (!/^[a-z0-9][a-z0-9_-]*$/i.test(slug || "")) return "";
  try {
    for (const raw of fs.readFileSync(agentEnvFile(slug), "utf8").split("\n")) {
      let line = raw.trim();
      if (line.startsWith("export ")) line = line.slice("export ".length).trim();
      if (line.startsWith("CANOPY_WEB_PAT=")) {
        return line.slice("CANOPY_WEB_PAT=".length).trim().replace(/^["']|["']$/g, "");
      }
    }
  } catch {
    return "";
  }
  return "";
}

// The agent whose repo this is: walk up from cwd for `.claude-plugin/plugin.json`
// and take its `name`.
function cwdSlug() {
  let dir = process.cwd();
  for (;;) {
    const manifest = path.join(dir, ".claude-plugin", "plugin.json");
    if (fs.existsSync(manifest)) {
      try {
        return (JSON.parse(fs.readFileSync(manifest, "utf8")) || {}).name || "";
      } catch {
        return "";
      }
    }
    const parent = path.dirname(dir);
    if (parent === dir) return "";
    dir = parent;
  }
}

function fileToken() {
  const tokenFile =
    process.env.CANOPY_WORKBENCH_TOKEN ||
    path.join(os.homedir(), ".claude", "canopy", "workbench-token");
  return fs.readFileSync(tokenFile, "utf8").trim();
}

// WHICH CHAT this session is driving, when it drives one. canopy mints a chat key
// when a runner claims a chat's turn (canopy-web `ChatKey`); sent as
// X-Canopy-Chat-Key beside the bearer token, it narrows the page tools to THAT
// chat's page — the bearer alone is the agent's login, which is in every chat
// the agent is in. The runner leaves it where this helper can look without a
// secret-looking variable (Claude Code strips those from this environment):
//   cloud:  ~/.canopy/chat/chat/<CANOPY_CHAT_SESSION>.key   (that variable is a
//           chat id, not a secret, so it survives)
//   laptop: ~/.canopy/chat/task/<emdash task>.key, the task read off the
//           session's worktree path the way the confined profile is found above.
// No key found = no header, and the server answers the way it did before keys.
function readKey(file) {
  try {
    const key = fs.readFileSync(file, "utf8").trim();
    return key.startsWith("chk_") ? key : "";
  } catch {
    return "";
  }
}

const SAFE_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$/;

function chatKey() {
  const root = path.join(os.homedir(), ".canopy", "chat");
  const chat = (process.env.CANOPY_CHAT_SESSION || "").trim();
  if (/^[0-9a-fA-F-]{8,64}$/.test(chat)) {
    const key = readKey(path.join(root, "chat", `${chat}.key`));
    if (key) return key;
  }
  // The task, found the SAME way the provenance headers find it: EMDASH_TASK_NAME
  // first. Claude Code does not run this helper in the session's worktree, so a
  // cwd-only guess found no task on a laptop and EVERY chat session there
  // connected without its key — no current_page, no page tools, for its whole
  // life — while the provenance headers beside it (which read the env) were fine.
  for (const cand of taskCandidates()) {
    const key = readKey(path.join(root, "task", `${cand}.key`));
    if (key) return key;
  }
  const worktrees = path.join(os.homedir(), "emdash", "worktrees") + path.sep;
  const cwd = process.cwd() + path.sep;
  if (!cwd.startsWith(worktrees)) return "";
  // Over-generating names is safe: only a task the runner wrote a key for has a file.
  for (const part of cwd.slice(worktrees.length).split(path.sep).filter(Boolean)) {
    for (const name of [part, part.startsWith("emdash-") ? part.slice("emdash-".length) : ""]) {
      for (const cand of [name, name.replace(/-[0-9a-z]+$/, "")]) {
        if (!cand || !SAFE_NAME.test(cand)) continue;
        const key = readKey(path.join(root, "task", `${cand}.key`));
        if (key) return key;
      }
    }
  }
  return "";
}

// PROVENANCE — what client this is and which turn/session it came from, the MCP
// side of src/orchestrator/provenance.py (same headers, same sources). Sent only
// beside a bearer: with no token the 401 must lead to the browser sign-in exactly
// as before. Computed once per connect, so on a laptop it reflects the by-task
// record the caller_context hook had written by then. Never throws.
const UUIDISH = /^[0-9a-fA-F-]{8,64}$/;
const PRINTABLE = /^[\x20-\x7e]{1,256}$/;

function pluginVersion() {
  try {
    const here = path.dirname(fileURLToPath(import.meta.url));
    return JSON.parse(fs.readFileSync(path.join(here, "..", ".claude-plugin", "plugin.json"), "utf8")).version || "unknown";
  } catch {
    return "unknown";
  }
}

// WHERE THE TASK COMES FROM (seen in a real `claude -p --debug`): the cwd here is ALWAYS the plugin root, so the worktree path below
// never matches when Claude Code runs this. EMDASH_TASK_NAME does arrive (emdash
// exports it into the session; not secret-looking, so not stripped), and so do
// CANOPY_TURN_ID / CANOPY_SESSION_ID / CANOPY_CALLER. CLAUDE_CODE_SESSION_ID does
// NOT: Claude Code runs this before it exports its own id (a nested run sees the
// OUTER session's). This runs ONCE per connection, so whatever it finds is the
// parent as of connect — the reason agents are also told to pass `parent` in the
// payload (caller_context hook), which is per-call and wins over these headers.
function taskCandidates() {
  const out = [];
  // Already the bare task name (no worktree suffix), so it is used as given.
  const named = (process.env.EMDASH_TASK_NAME || "").trim();
  if (named && SAFE_NAME.test(named)) out.push(named);
  const parts = process.cwd().split(path.sep);
  for (let i = 0; i < parts.length; i++) {
    if (parts[i] !== "worktrees") continue;
    for (const p of parts.slice(i + 1, i + 3)) {
      if (!p.startsWith("emdash-")) continue;
      const leaf = p.slice("emdash-".length);
      for (const n of [leaf.replace(/-[0-9a-z]+$/i, ""), leaf]) {
        if (n && SAFE_NAME.test(n) && !out.includes(n)) out.push(n);
      }
    }
  }
  return out;
}

function provenanceHeaders() {
  const h = { "X-Canopy-Client": `canopy-mcp/${pluginVersion()}` };
  try {
    const env = process.env;
    const ok = (v, re) => (typeof v === "string" && PRINTABLE.test(v.trim()) && (!re || re.test(v.trim())) ? v.trim() : "");
    let turn = ok(env.CANOPY_TURN_ID, UUIDISH);
    let session = ok(env.CANOPY_SESSION_ID, UUIDISH);
    let claude = ok(env.CLAUDE_CODE_SESSION_ID || env.CLAUDE_SESSION_ID, UUIDISH);
    if ((!turn || !session) && env.CANOPY_CALLER) {
      const c = readProfile(env.CANOPY_CALLER) || {};
      turn = turn || ok(c.turn_id, UUIDISH);
      session = session || ok((c.conversation || {}).session_id, UUIDISH);
    }
    // The task name only LOCATES this machine's by-task record; it is never sent —
    // canopy-web derives runner, runner type and host from the parent turn.
    if (!turn || !session || !claude) {
      for (const n of taskCandidates()) {
        const rec = readProfile(path.join(os.homedir(), ".canopy", "caller", "by-task", `${n}.json`));
        if (!rec) continue;
        turn = turn || ok(rec.turn_id, UUIDISH);
        session = session || ok(rec.session_id, UUIDISH);
        claude = claude || ok(rec.claude_session_id, UUIDISH);
        break;
      }
    }
    // The connect usually happens BEFORE the first prompt, so before the hook has
    // written the by-task record. The runner's pending pointer (left for that hook,
    // read here and never consumed) names the turn being delivered; canopy-web
    // resolves the turn's chat session from it. Only while fresh, as provenance.py.
    if (!turn) {
      for (const n of taskCandidates()) {
        const rec = readProfile(path.join(os.homedir(), ".canopy", "caller", "pending", `${n}.json`));
        const age = Date.now() / 1000 - Number((rec && rec.written_at) || 0);
        if (rec && rec.task === n && age >= 0 && age <= 120) {
          turn = ok(rec.turn_id, UUIDISH);
          if (turn) break;
        }
      }
    }
    if (turn) h["X-Canopy-Parent-Turn"] = turn;
    if (session) h["X-Canopy-Parent-Session"] = session;
    if (claude) h["X-Canopy-Claude-Session"] = claude;
  } catch {
    // best-effort: the client header alone is still true
  }
  return h;
}

// THIS TURN'S OWN LOGIN (the turn-scoped agent token; see src/orchestrator/turn_agent_token.py). The cloud
// runner asks canopy-web for a short-lived login as the turn's agent, revoked when the
// turn ends, and leaves it at ~/.canopy/agent-token/turn/<CANOPY_TURN_ID>.token — the
// variable is a turn id, not a secret, so it survives the stripping. Preferred over the
// agent's stored canopy-pat below, which stays the fallback. Only the cloud runner
// writes it: its `claude -p` connects once per turn. A laptop session outlives its
// turn, so a token revoked at turn end would strand its MCP connection.
function turnAgentToken() {
  const turn = (process.env.CANOPY_TURN_ID || "").trim();
  if (!/^[0-9a-fA-F-]{8,64}$/.test(turn)) return "";
  try {
    return fs.readFileSync(path.join(os.homedir(), ".canopy", "agent-token", "turn", `${turn}.token`), "utf8").trim();
  } catch {
    return "";
  }
}

// THIS SESSION'S OWN LOGIN, on a laptop (phase 2 of the same spec). An emdash turn
// finishes as soon as its session exists, so a turn login would strand this connection;
// canopy-web instead issues a login tied to the SESSION, held while it stays live on this
// runner. Asked through the canopy CLI (`canopy agent session-token`), which finds the
// session's turn (EMDASH_TASK_NAME / the caller record) and holds this box's runner token
// — neither is something this helper should hold. With no session login the CLI answers
// with one this machine signed for (src/orchestrator/machine_login.py). "" on any miss,
// and the stored canopy-pat below stays the fallback.
function sessionAgentToken(slug) {
  if (!/^[a-z0-9][a-z0-9_-]*$/i.test(slug) || process.env.CANOPY_TURN_AGENT_TOKEN === "0") return "";
  const local = path.join(os.homedir(), ".local", "bin", "canopy");
  for (const cli of [local, "canopy"]) {
    try {
      const r = spawnSync(cli, ["agent", "session-token", "--slug", slug],
                          { encoding: "utf8", timeout: 5000, stdio: ["ignore", "pipe", "ignore"] });
      const token = (r.status === 0 && r.stdout ? r.stdout : "").trim();
      if (token) return token;
      if (r.error === undefined) return "";   // it ran and had none: do not try another copy
    } catch {
      // try the next
    }
  }
  return "";
}

// AN AGENT'S SESSION NEVER ACTS AS THE PERSON WHOSE MACHINE IT RUNS ON (canopy-web:
// "an agent acts as itself, or as you only under an act-as-you permission you
// granted"). A runner names the agent in CANOPY_AGENT for every agent turn, laptop and
// cloud; such a session acts with the agent's own login or with nothing — never the
// operator's workbench-token, which is the person's whole canopy. The same rule as the
// canopy CLI (`canopy_web.resolve_token`), with the same opt-out for a human working
// in an agent's repo: CANOPY_ALLOW_OPERATOR_IDENTITY=1.
function agentSession() {
  const slug = (process.env.CANOPY_AGENT || "").trim();
  return /^[a-z0-9][a-z0-9_-]*$/i.test(slug) && process.env.CANOPY_ALLOW_OPERATOR_IDENTITY !== "1";
}

function operatorToken() {
  return agentSession() ? "" : fileToken();
}

// WHY AN AGENT'S STORED LOGIN WAS USED. canopy-web records every use of an agent's stored
// canopy-pat while that fallback is under review, with the reason a client sends in
// X-Canopy-Login-Fallback (a short code). The cloud runner names its own in
// CANOPY_LOGIN_FALLBACK; otherwise this helper says what it missed. Sent only when the
// token came from a stored-login tier; canopy-web ignores it on any other token.
function loginFallbackReason() {
  const runner = (process.env.CANOPY_LOGIN_FALLBACK || "").trim().toLowerCase();
  if (/^[a-z0-9._:-]{1,64}$/.test(runner)) return runner;
  if (process.env.CANOPY_TURN_AGENT_TOKEN === "0") return "opted-out";
  if (/^[0-9a-fA-F-]{8,64}$/.test((process.env.CANOPY_TURN_ID || "").trim())) return "turn-token-file-miss";
  if ((process.env.CANOPY_AGENT || "").trim()) return "session-token-miss";
  return "no-turn";
}

let headers = {};
try {
  let fallback = "";
  const stored = (t) => {
    if (t) fallback = loginFallbackReason();
    return t;
  };
  // Run in an agent's repo with no CANOPY_AGENT: that agent, when it has a login here.
  const repoAgentToken = () => {
    const slug = cwdSlug();
    const pat = slugEnvPat(slug);
    return pat && (sessionAgentToken(slug) || stored(pat));
  };
  const token =
    scoped.token ||
    turnAgentToken() ||
    sessionAgentToken((process.env.CANOPY_AGENT || "").trim()) ||
    stored((process.env.CANOPY_WEB_PAT || "").trim()) ||
    stored(slugEnvPat(process.env.CANOPY_AGENT)) ||
    repoAgentToken() ||
    operatorToken();
  if (token) {
    headers = { ...provenanceHeaders(), Authorization: `Bearer ${token}` };
    if (fallback) headers["X-Canopy-Login-Fallback"] = fallback;
    const key = chatKey();
    if (key) headers["X-Canopy-Chat-Key"] = key;
  }
} catch (err) {
  // Missing/unreadable token file: emit no auth header. canopy-web returns 401 and
  // Claude Code offers the browser sign-in (/mcp shows the server as needing auth).
  // Never throw: a helper that crashes produces the same empty-and-silent result
  // this file exists to eliminate.
  headers = {};
}

process.stdout.write(JSON.stringify(headers));

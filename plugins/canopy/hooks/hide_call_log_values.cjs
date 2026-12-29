'use strict';
// Loaded into every Node process of an agent's Bash calls (`NODE_OPTIONS=--require`, set by
// agent_session_start.py), so that Playwright never prints a live login.
//
// When a Playwright request fails, its error carries a call log with every header sent, the
// session cookie included, and an uncaught error prints it into the conversation. Claude Code
// lets a hook replace the output of a command that succeeded, but not of one that FAILED, and
// this one fails. So the value is taken out before it is printed:
//
// 1. in Playwright's own code, where it writes a header into its call log. That covers every
//    way a script can print the error (uncaught, console.error, JSON), and Playwright for
//    Python, whose driver is a Node process;
// 2. as a net should Playwright reword that code, in an uncaught error just before Node prints
//    it. `uncaughtExceptionMonitor` observes only: the exit code and the output stay as they were.
//
// It must never break or change another program: any failure here is swallowed, and only files of
// Playwright itself are touched. Plain old syntax, because it runs under whatever Node there is.

try {
  const Module = require('module');
  const HIDDEN = '[hidden]';
  const SECRET = /^(?:cookie|set-cookie|authorization|proxy-authorization)$/i;
  const COOKIE_ATTRIBUTE = /^\s*(?:path|domain|expires|max-age|samesite|secure|httponly|partitioned|priority)\s*(?:=[^=]*)?$/i;

  // Names stay, values go. credential_guard.py's `_hide_value` is the same rule in Python.
  const hide = function (name, value) {
    try {
      const text = String(value);
      if (!SECRET.test(name)) return value;
      if (/authorization$/i.test(name)) return text.replace(/^(\s*[A-Za-z][\w-]*\s+)?[^]*$/, '$1' + HIDDEN);
      return text.split(';').map(function (part, i) {
        if (!part.trim() || (i > 0 && /^set-/i.test(name) && COOKIE_ATTRIBUTE.test(part))) return part;
        const eq = part.indexOf('=');
        return eq < 0 ? part.replace(/\S[^]*/, HIDDEN) : part.slice(0, eq + 1) + HIDDEN;
      }).join(';');
    } catch (e) {
      return HIDDEN;
    }
  };
  Object.defineProperty(globalThis, '__canopyHideHeader', { value: hide });

  // `progress.log(`  ${name}: ${value}`)` (`fetchLog(…)` in newer versions), and nothing else.
  const LOGS_HEADER = /([lL]og\(`  \$\{(\w+)\}: \$\{)(\w+)(\}`\))/g;
  const compile = Module.prototype._compile;
  Module.prototype._compile = function (content, filename) {
    try {
      if (typeof content === 'string' && /[\\/]playwright[^\\/]*[\\/]/.test(filename)) {
        arguments[0] = content.replace(LOGS_HEADER, '$1globalThis.__canopyHideHeader($2, $3)$4');
      }
    } catch (e) { /* load it as it is */ }
    return compile.apply(this, arguments);
  };

  const LOG_LINE = /^((?:\s|\x1b\[[\d;]*m)*- )([\w-]+)(: )([^\r\n\x1b]*)/gm;
  const clean = function (text) {
    return text.replace(LOG_LINE, function (all, dash, name, colon, value) {
      return SECRET.test(name) ? dash + name + colon + hide(name, value) : all;
    });
  };
  process.on('uncaughtExceptionMonitor', function (error) {
    try {
      for (let e = error, depth = 0; e && typeof e === 'object' && depth < 5; e = e.cause, depth++) {
        ['message', 'stack'].forEach(function (key) {
          if (typeof e[key] !== 'string' || e[key].indexOf('Call log:') < 0) return;
          const cleaned = clean(e[key]);
          if (cleaned !== e[key]) e[key] = cleaned;
        });
        if (Array.isArray(e.log)) {
          e.log.forEach(function (line, i) { if (typeof line === 'string') e.log[i] = clean(line); });
        }
      }
    } catch (e) { /* print it as it is */ }
  });
} catch (e) { /* never stop the program this is loaded into */ }

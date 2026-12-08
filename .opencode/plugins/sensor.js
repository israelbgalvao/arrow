import { execFileSync } from "node:child_process";
import path from "node:path";

const EDIT_TOOLS = new Set([
  "edit",
  "write",
  "patch",
  "multiedit",
  "multieditfile",
  "apply_patch",
]);

const FORBIDDEN_GIT_SUBCOMMANDS = new Set([
  "commit-tree",
  "update-ref",
  "hash-object",
  "mktree",
  "filter-branch",
  "filter-repo",
  "rebase",
  "reset",
  "replace",
  "notes",
  "am",
  "apply",
  "cherry-pick",
  "revert",
  "merge",
  "pull",
  "tag",
  "config",
  "stash",
  "worktree",
  "checkout",
  "restore",
  "switch",
]);

const GIT_GLOBAL_WITH_VALUE = new Set([
  "-c",
  "-C",
  "--git-dir",
  "--work-tree",
  "--namespace",
  "--exec-path",
  "--super-prefix",
  "--config-env",
]);

function isPlainObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

function toText(v) {
  if (typeof v === "string") return v;
  if (v == null) return "";
  return String(v);
}

function tokenizeShell(command) {
  const tokens = [];
  let current = "";
  let quote = null;
  let escape = false;
  for (let i = 0; i < command.length; i++) {
    const ch = command[i];
    if (escape) {
      current += ch;
      escape = false;
      continue;
    }
    if (ch === "\\" && quote !== "'") {
      escape = true;
      continue;
    }
    if (quote) {
      if (ch === quote) {
        quote = null;
      } else {
        current += ch;
      }
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      continue;
    }
    if (/\s/.test(ch)) {
      if (current) {
        tokens.push(current);
        current = "";
      }
      continue;
    }
    if (ch === ";" || ch === "|" || ch === "&" || ch === "(" || ch === ")" || ch === "<" || ch === ">") {
      if (current) {
        tokens.push(current);
        current = "";
      }
      let op = ch;
      const next = command[i + 1];
      if ((ch === "|" && next === "|") || (ch === "&" && next === "&") || (ch === ">" && next === ">") || (ch === "<" && next === "<")) {
        op = ch + next;
        i++;
      }
      tokens.push(op);
      continue;
    }
    current += ch;
  }
  if (current) tokens.push(current);
  return tokens;
}

function splitSegments(tokens) {
  const segments = [];
  let cur = [];
  const seps = new Set([";", "|", "||", "&&"]);
  for (const t of tokens) {
    if (seps.has(t)) {
      if (cur.length) segments.push(cur);
      cur = [];
    } else {
      cur.push(t);
    }
  }
  if (cur.length) segments.push(cur);
  return segments;
}

function stripAssignmentPrefix(tokens) {
  let i = 0;
  while (i < tokens.length && /^[A-Za-z_][A-Za-z0-9_]*=.*/.test(tokens[i])) i++;
  return tokens.slice(i);
}

function parseGitInvocation(tokens) {
  const t = stripAssignmentPrefix(tokens);
  if (t[0] !== "git") return null;
  let i = 1;
  while (i < t.length) {
    const tok = t[i];
    if (tok === "--") {
      i++;
      break;
    }
    if (tok === "-c" || tok === "-C") {
      i += 2;
      continue;
    }
    if (GIT_GLOBAL_WITH_VALUE.has(tok)) {
      if (tok.includes("=")) {
        i++;
      } else {
        i += 2;
      }
      continue;
    }
    if (tok.startsWith("--")) {
      const eq = tok.indexOf("=");
      if (eq !== -1) {
        i++;
        continue;
      }
      i++;
      continue;
    }
    if (tok.startsWith("-") && tok.length > 1) {
      i++;
      continue;
    }
    return { subcommand: tok, argv: t.slice(i), tokens: t };
  }
  return { subcommand: null, argv: t.slice(i), tokens: t };
}

function hasShortNoVerify(tokens) {
  for (let i = 0; i < tokens.length; i++) {
    const tok = tokens[i];
    if (tok === "--") return false;
    if (tok === "--message" || tok === "-m") {
      i++; // skip value
      continue;
    }
    if (tok.startsWith("--message=")) continue;
    if (tok.startsWith("-m") && tok.length > 2) {
      // -mmsg attached value
      continue;
    }
    if (tok === "-m") continue;
    if (tok.startsWith("-") && !tok.startsWith("--") && tok.length > 1) {
      const flags = tok.slice(1);
      const mIdx = flags.indexOf("m");
      const flagPart = mIdx === -1 ? flags : flags.slice(0, mIdx);
      if (flagPart.includes("n")) return true;
    }
  }
  return false;
}

function mentionsHooksPath(command) {
  return /hooksPath|core\.hooksPath|GIT_CONFIG|\.git\/hooks|\.git\\hooks/i.test(command);
}

function rawMentionsGitCommit(command) {
  return /\bgit\b[\s\S]*\bcommit\b/.test(command);
}

function containsForbiddenGitSubcommand(command) {
  const tokens = tokenizeShell(command);
  const segments = splitSegments(tokens);
  for (const seg of segments) {
    const inv = parseGitInvocation(seg);
    if (!inv || !inv.subcommand) continue;
    if (FORBIDDEN_GIT_SUBCOMMANDS.has(inv.subcommand)) return inv.subcommand;
  }
  return null;
}

function findGitCommits(command) {
  const tokens = tokenizeShell(command);
  const segments = splitSegments(tokens);
  const commits = [];
  for (const seg of segments) {
    const inv = parseGitInvocation(seg);
    if (inv && inv.subcommand === "commit") commits.push(inv);
  }
  return commits;
}

function runSensor(worktree) {
  const python = process.platform === "win32" ? ".venv\\Scripts\\python.exe" : ".venv/bin/python";
  const cmd = path.join(worktree, python);
  const args = [path.join(worktree, ".sensor", "sensor.py")];
  try {
    const out = execFileSync(cmd, args, {
      cwd: worktree,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
      timeout: 30 * 60 * 1000,
    });
    return { code: 0, output: out || "" };
  } catch (err) {
    const stdout = typeof err.stdout === "string" ? err.stdout : err.stdout?.toString?.("utf8") || "";
    const stderr = typeof err.stderr === "string" ? err.stderr : err.stderr?.toString?.("utf8") || "";
    const code = typeof err.status === "number" ? err.status : 1;
    const output = [stdout, stderr].filter(Boolean).join("");
    return { code, output: output || toText(err.message) };
  }
}

function normalizePath(p) {
  return p.replace(/\\/g, "/");
}

function isOutsideArrow(targetPath, worktree) {
  if (!targetPath) return false;
  const raw = toText(targetPath).trim();
  if (!raw) return false;
  if (/^[a-zA-Z]+:\/\//.test(raw)) return false;
  const abs = path.isAbsolute(raw) ? path.normalize(raw) : path.normalize(path.join(worktree, raw));
  const rel = path.relative(path.normalize(worktree), abs);
  const relNorm = normalizePath(rel);
  if (relNorm === "" || relNorm === ".") return true;
  if (relNorm === ".." || relNorm.startsWith("../")) return true;
  if (relNorm === "arrow" || relNorm.startsWith("arrow/")) return false;
  return true;
}

function extractPathsFromPatch(text) {
  const paths = [];
  if (!text) return paths;
  const lines = text.split(/\r?\n/);
  for (const line of lines) {
    let m = line.match(/^\*\*\* (?:Add|Update|Delete) File: (.+)$/);
    if (m) {
      paths.push(m[1].trim());
      continue;
    }
    m = line.match(/^\*\*\* Move to: (.+)$/);
    if (m) {
      paths.push(m[1].trim());
      continue;
    }
    m = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
    if (m) {
      paths.push(m[1].trim());
      paths.push(m[2].trim());
      continue;
    }
    m = line.match(/^\+\+\+ b\/(.+)$/);
    if (m) {
      paths.push(m[1].trim());
      continue;
    }
    m = line.match(/^--- a\/(.+)$/);
    if (m) {
      paths.push(m[1].trim());
      continue;
    }
  }
  return paths;
}

function collectCandidatePaths(event) {
  const paths = [];
  const meta = isPlainObject(event.metadata) ? event.metadata : {};
  const args = isPlainObject(meta.args) ? meta.args : (isPlainObject(event.args) ? event.args : {});
  const resources = isPlainObject(event.resources) ? event.resources : {};
  for (const obj of [meta, args, resources, event]) {
    if (!isPlainObject(obj)) continue;
    for (const key of ["filePath", "path", "file", "filename"]) {
      if (typeof obj[key] === "string" && obj[key].trim()) paths.push(obj[key].trim());
    }
  }
  for (const obj of [meta, args, resources, event]) {
    if (!isPlainObject(obj)) continue;
    for (const key of ["patch", "patchText", "text", "input", "content", "command"]) {
      const val = obj[key];
      if (typeof val === "string" && (val.includes("*** ") || val.includes("diff --git "))) {
        paths.push(...extractPathsFromPatch(val));
      }
    }
  }
  return [...new Set(paths)];
}

function getCommand(event) {
  const meta = isPlainObject(event.metadata) ? event.metadata : {};
  const resources = isPlainObject(event.resources) ? event.resources : {};
  const args = isPlainObject(event.args) ? event.args : {};
  const metaArgs = isPlainObject(meta.args) ? meta.args : {};
  return (
    toText(meta.command) ||
    toText(resources.command) ||
    toText(args.command) ||
    toText(metaArgs.command) ||
    toText(event.command)
  );
}

function getToolName(event) {
  const meta = isPlainObject(event.metadata) ? event.metadata : {};
  return toText(meta.tool || event.tool || event.name || "").toLowerCase();
}

async function deny(message, ctx, event) {
  if (ctx && ctx.session && typeof ctx.session.prompt === "function" && event && event.sessionID) {
    event.effect = "deny";
    event.message = message;
    try {
      await ctx.session.prompt({ sessionID: event.sessionID, text: message });
    } catch {
      // still deny
    }
    return message;
  }
  if (event) {
    event.effect = "deny";
    event.message = message;
  }
  throw new Error(message);
}

async function review(event, worktree, ctx) {
  const tool = getToolName(event);
  const command = getCommand(event);

  // Rule 4: editing tools must target arrow/ only
  if (EDIT_TOOLS.has(tool)) {
    const paths = collectCandidatePaths(event);
    for (const p of paths) {
      if (isOutsideArrow(p, worktree)) {
        const msg = `SENSOR: edição bloqueada. Arquivo fora de arrow/ não pode ser alterado por este agente: ${p}`;
        await deny(msg, ctx, event);
        return;
      }
    }
  }

  const isBash = tool === "bash" || tool === "shell" || tool === "terminal" || (command && !tool);
  if (!isBash || !command.trim()) return;

  // Rule 2: deny --no-verify anywhere in raw bash command text
  if (command.includes("--no-verify")) {
    const msg = `SENSOR: comando bloqueado. --no-verify/-n em git commit não é permitido. Comando: ${command}`;
    await deny(msg, ctx, event);
    return;
  }

  // Rule 2: deny dangerous mentions before anything else
  if (mentionsHooksPath(command)) {
    const msg = `SENSOR: comando bloqueado. Menção a hooksPath/.git/hooks/GIT_CONFIG_* não é permitida: ${command}`;
    await deny(msg, ctx, event);
    return;
  }

  // Rule 2: deny forbidden git subcommands (token-aware)
  const forbidden = containsForbiddenGitSubcommand(command);
  if (forbidden) {
    const msg = `SENSOR: comando bloqueado. Subcomando git proibido: ${forbidden}. Comando: ${command}`;
    await deny(msg, ctx, event);
    return;
  }

  // Rule 3: parse git commits token-wise
  const commits = findGitCommits(command);

  // Rule 2 (adjustment): if raw text mentions git + commit but parser didn't find direct git commit, deny
  if (rawMentionsGitCommit(command) && commits.length === 0) {
    const msg = "SENSOR: chame git commit diretamente, sem embrulhar em outro comando.";
    await deny(msg, ctx, event);
    return;
  }

  for (const inv of commits) {
    if (hasShortNoVerify(inv.tokens)) {
      const msg = `SENSOR: comando bloqueado. --no-verify/-n em git commit não é permitido. Comando: ${command}`;
      await deny(msg, ctx, event);
      return;
    }

    // if command contains a raw "git...commit" elsewhere but we also found a direct commit,
    // still safe to evaluate the direct commit; but block obvious wrapping with direct commit? not needed.
    // Rule 1: run sensor on git commit
    const result = runSensor(worktree);
    if (result.code !== 0) {
      const msg = `SENSOR: commit negado. Corrija o código em arrow/ e tente de novo.\n${result.output}`;
      await deny(msg, ctx, event);
      return;
    }
    return;
  }

  return;
}

const plugin = {
  id: "quality-sensor",
  setup(ctx) {
    ctx.permission.hook("evaluate", async (event) => {
      const worktree = ctx.worktree || ctx.cwd || process.cwd();
      await review(event, worktree, ctx);
    });
  },
  server(input) {
    const worktree = (input && (input.worktree || input.cwd)) || process.cwd();
    return {
      "tool.execute.before": async (call, output) => {
        const event = {
          sessionID: call?.sessionID || output?.sessionID,
          tool: call?.tool || call?.name || output?.tool,
          metadata: {
            tool: call?.tool || call?.name || output?.tool,
            command: call?.args?.command || call?.input?.command || output?.args?.command || output?.input?.command,
            args: call?.args || call?.input || output?.args || output?.input || {},
          },
          args: call?.args || call?.input || output?.args || output?.input || {},
          resources: call?.args || call?.input || output?.args || output?.input || {},
        };
        await review(event, worktree, null);
      },
    };
  },
};

export default plugin;

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const script = fileURLToPath(new URL("./polish-release-notes.mjs", import.meta.url));

function runPolisher(t, { original = "A useful change", output = "### Improvements\n- Better results\n__RELEASE_NOTES_COMPLETE__", messages = [output], rawOutput, dryRun = false, fail = false, prs = {}, model } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "release-notes-test-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const edited = join(dir, "edited");
  const argsFile = join(dir, "args");
  const envFile = join(dir, "env");
  const promptFile = join(dir, "prompt");
  const gh = `#!/usr/bin/env node
const fs = require("node:fs");
const args = process.argv.slice(2);
if (args[0] === "release" && args[1] === "view") {
  console.log(JSON.stringify({body: ${JSON.stringify(original)}}));
} else if (args[0] === "release" && args[1] === "edit") {
  fs.writeFileSync(${JSON.stringify(edited)}, fs.readFileSync(0, "utf8"));
} else if (args[0] === "pr" && args[1] === "view") {
  const prs = ${JSON.stringify(prs)};
  if (!prs[args[2]]) process.exit(1);
  console.log(JSON.stringify(prs[args[2]]));
} else {
  console.error("Unexpected gh command", args);
  process.exit(1);
}
`;
  const copilot = `#!/usr/bin/env node
const fs = require("node:fs");
fs.writeFileSync(${JSON.stringify(argsFile)}, JSON.stringify(process.argv.slice(2)));
fs.writeFileSync(${JSON.stringify(envFile)}, JSON.stringify({token: process.env.GITHUB_TOKEN, ghToken: process.env.GH_TOKEN}));
fs.writeFileSync(${JSON.stringify(promptFile)}, fs.readFileSync(0, "utf8"));
${fail ? 'console.error("authentication rejected test-token"); process.exit(1);' : `
const messages = ${JSON.stringify(messages)};
const rawOutput = ${JSON.stringify(rawOutput ?? null)};
const args = process.argv.slice(2);
const json = args[args.indexOf("--output-format") + 1] === "json";
const events = [{type: "session.start", data: {}}, ...messages.map(content => ({type: "assistant.message", data: {content}})), {type: "session.idle", data: {}}];
process.stdout.write(rawOutput ?? (json ? events.map(event => JSON.stringify(event)).join("\\n") + "\\n" : messages.join("\\n")));`}
`;
  writeFileSync(join(dir, "gh"), gh, { mode: 0o755 });
  writeFileSync(join(dir, "copilot"), copilot, { mode: 0o755 });
  const result = spawnSync(process.execPath, [script], {
    encoding: "utf8",
    env: {
      PATH: `${dir}:${process.env.PATH}`,
      HOME: dir,
      GH_TOKEN: "test-token",
      GITHUB_TOKEN: "test-token",
      GITHUB_REPOSITORY: "FalkorDB/example",
      RELEASE_TAG: "v1.0.0",
      PRODUCT: "Example",
      DRY_RUN: String(dryRun),
      ...(model ? { COPILOT_MODEL: model } : {}),
    },
  });
  return {
    result,
    args: () => JSON.parse(readFileSync(argsFile, "utf8")),
    prompt: () => readFileSync(promptFile, "utf8"),
    copilotEnv: () => JSON.parse(readFileSync(envFile, "utf8")),
    edited: () => readFileSync(edited, "utf8"),
    editExists: () => {
      try {
        readFileSync(edited);
        return true;
      } catch (error) {
        if (error.code === "ENOENT") return false;
        throw error;
      }
    },
  };
}

test("rewrites notes using Copilot and preserves the original", (t) => {
  const run = runPolisher(t);
  assert.equal(run.result.status, 0, run.result.stderr);
  assert.match(run.edited(), /### Improvements\n- Better results/);
  assert.doesNotMatch(run.edited(), /__RELEASE_NOTES_COMPLETE__/);
  assert.match(run.edited(), /<summary>Original generated notes<\/summary>\n\nA useful change/);
  assert.ok(run.args().includes("--available-tools="));
  assert.ok(run.args().includes("--disable-builtin-mcps"));
  assert.ok(run.args().includes("--no-custom-instructions"));
  assert.equal(run.args()[run.args().indexOf("--output-format") + 1], "json");
  assert.deepEqual(run.copilotEnv(), { token: "test-token" });
});

test("the configured Copilot model is passed to the CLI", (t) => {
  const run = runPolisher(t, { model: "test-model" });
  assert.equal(run.result.status, 0, run.result.stderr);
  assert.equal(run.args()[run.args().indexOf("--model") + 1], "test-model");
});

test("dry runs print the rewritten notes without editing the release", (t) => {
  const run = runPolisher(t, { dryRun: true });
  assert.equal(run.result.status, 0, run.result.stderr);
  assert.match(run.result.stdout, /Better results/);
  assert.equal(run.editExists(), false);
});

test("a failed Copilot invocation leaves the release unchanged", (t) => {
  const run = runPolisher(t, { fail: true });
  assert.notEqual(run.result.status, 0);
  assert.ok(run.args().includes("--available-tools="));
  assert.match(run.result.stderr, /authentication rejected/);
  assert.doesNotMatch(run.result.stderr, /test-token/);
  assert.equal(run.editExists(), false);
});

test("an empty Copilot response leaves the release unchanged", (t) => {
  const run = runPolisher(t, { output: "  \n" });
  assert.notEqual(run.result.status, 0);
  assert.ok(run.args().includes("--available-tools="));
  assert.equal(run.editExists(), false);
});

test("an incomplete Copilot response leaves the release unchanged", (t) => {
  const run = runPolisher(t, { output: "### Improvements\n- An incomplete sentence" });
  assert.notEqual(run.result.status, 0);
  assert.match(run.result.stderr, /completion marker/i);
  assert.equal(run.editExists(), false);
});

test("continued Copilot replies leave the release unchanged", (t) => {
  const run = runPolisher(t, {
    messages: ["A partial sentence", "A duplicated complete answer\n__RELEASE_NOTES_COMPLETE__"],
  });
  assert.notEqual(run.result.status, 0);
  assert.equal(run.editExists(), false);
});

test("a missing assistant message leaves the release unchanged", (t) => {
  const run = runPolisher(t, { messages: [] });
  assert.notEqual(run.result.status, 0);
  assert.match(run.result.stderr, /assistant.message/i);
  assert.equal(run.editExists(), false);
});

test("malformed Copilot events leave the release unchanged", (t) => {
  const run = runPolisher(t, { rawOutput: "not-json\n" });
  assert.notEqual(run.result.status, 0);
  assert.match(run.result.stderr, /invalid.*json/i);
  assert.equal(run.editExists(), false);
});

test("an assistant message without text leaves the release unchanged", (t) => {
  const run = runPolisher(t, { rawOutput: '{"type":"assistant.message","data":{}}\n' });
  assert.notEqual(run.result.status, 0);
  assert.match(run.result.stderr, /assistant.message/i);
  assert.equal(run.editExists(), false);
});

test("a completion marker without release notes leaves the release unchanged", (t) => {
  const run = runPolisher(t, { output: "__RELEASE_NOTES_COMPLETE__" });
  assert.notEqual(run.result.status, 0);
  assert.equal(run.editExists(), false);
});

test("a completion marker followed by extra text leaves the release unchanged", (t) => {
  const run = runPolisher(t, { output: "Notes\n__RELEASE_NOTES_COMPLETE__\nExtra" });
  assert.notEqual(run.result.status, 0);
  assert.equal(run.editExists(), false);
});

test("a repeated completion marker leaves the release unchanged", (t) => {
  const run = runPolisher(t, { output: "Notes\n__RELEASE_NOTES_COMPLETE__\nRepeated notes\n__RELEASE_NOTES_COMPLETE__" });
  assert.notEqual(run.result.status, 0);
  assert.equal(run.editExists(), false);
});

test("an oversized prompt fails explicitly without editing the release", (t) => {
  const run = runPolisher(t, { original: "a".repeat(1_000_000) });
  assert.notEqual(run.result.status, 0);
  assert.match(run.result.stderr, /prompt.*too large/i);
  assert.equal(run.editExists(), false);
});

test("sends full PR descriptions exceeding the argument limit on stdin", (t) => {
  const prs = {};
  const links = [];
  for (let number = 1; number <= 30; number++) {
    links.push(`https://github.com/FalkorDB/example/pull/${number}`);
    prs[number] = { number, title: `Change ${number}`, author: { login: "author" }, labels: [], body: "x".repeat(3990) + `end-${number}` };
  }
  const run = runPolisher(t, { original: links.join("\n"), prs });
  assert.equal(run.result.status, 0, run.result.stderr);
  assert.ok(Buffer.byteLength(run.prompt(), "utf8") > 100_000);
  assert.match(run.prompt(), /end-1\n<\/description>/);
  assert.match(run.prompt(), /end-30\n<\/description>/);
});

test("reports when a PR description exceeds the configured limit", (t) => {
  const prs = { 1: { number: 1, title: "Change", author: { login: "author" }, labels: [], body: "x".repeat(4000) + "beyond-limit" } };
  const run = runPolisher(t, { original: "https://github.com/FalkorDB/example/pull/1", prs });
  assert.equal(run.result.status, 0, run.result.stderr);
  assert.match(run.result.stderr, /truncated.*1.*4000/i);
  assert.match(run.prompt(), new RegExp(`<description>\\n${"x".repeat(4000)}\\n</description>`));
  assert.doesNotMatch(run.prompt(), /beyond-limit/);
});

test("processes 400 PRs within the total description limit", (t) => {
  const prs = {};
  const links = [];
  for (let number = 1; number <= 400; number++) {
    links.push(`https://github.com/FalkorDB/example/pull/${number}`);
    prs[number] = { number, title: `Change ${number}`, author: { login: "author" }, labels: [], body: "x".repeat(500) + "beyond-limit" };
  }
  const run = runPolisher(t, { original: links.join("\n"), prs });
  assert.equal(run.result.status, 0, run.result.stderr);
  assert.match(run.prompt(), /<pr number="400"/);
  assert.match(run.result.stderr, /truncated 400.*500/i);
  assert.doesNotMatch(run.prompt(), /beyond-limit/);
  assert.match(run.edited(), /pull\/400/);
});

test("large PR descriptions are shared within the prompt limit", (t) => {
  const prs = {};
  const links = [];
  for (let number = 1; number <= 30; number++) {
    links.push(`https://github.com/FalkorDB/example/pull/${number}`);
    prs[number] = { number, title: `Change ${number}`, author: { login: "author" }, labels: [], body: "é".repeat(4000) };
  }
  const run = runPolisher(t, { original: links.join("\n"), prs });
  assert.equal(run.result.status, 0, run.result.stderr);
  const prompt = run.prompt();
  assert.ok(Buffer.byteLength(prompt, "utf8") <= 1_000_000);
  assert.match(prompt, /<pr number="1"/);
  assert.match(prompt, /<pr number="30"/);
  assert.match(run.edited(), /pull\/30/);
});

test("reruns retain the original rather than rewriting the polished text", (t) => {
  const original = "<!-- polished-release-notes -->\nOld rewrite\n\n<details>\n<summary>Original generated notes</summary>\n\nOriginal content\n</details>\n";
  const run = runPolisher(t, { original });
  assert.equal(run.result.status, 0, run.result.stderr);
  assert.match(run.edited(), /Original content/);
  assert.doesNotMatch(run.edited(), /Old rewrite/);
  const prompt = run.prompt();
  assert.match(prompt, /Original content/);
  assert.doesNotMatch(prompt, /Old rewrite/);
});

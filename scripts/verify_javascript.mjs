import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";

const require = createRequire(resolve("package.json"));
const ts = require("typescript");
const source = readFileSync(0, "utf8");
const file = ts.createSourceFile(process.argv[2], source, ts.ScriptTarget.Latest);
const comments = new Map();

function visit(node) {
  if (ts.isJsxText(node)) return;
  const children = node.getChildren(file);
  if (children.length && !ts.isJSDoc(node)) {
    for (const child of children) visit(child);
    return;
  }
  const leading = ts.getLeadingCommentRanges(source, node.pos) ?? [];
  const trailing = ts.getTrailingCommentRanges(source, node.pos) ?? [];
  for (const range of [...leading, ...trailing]) {
    const { line } = file.getLineAndCharacterOfPosition(range.pos);
    comments.set(range.pos, [line + 1, source.slice(range.pos, range.end)]);
  }
}

visit(file);
const ordered = [...comments.entries()].sort(([a], [b]) => a - b);
process.stdout.write(JSON.stringify(ordered.map(([, comment]) => comment)));

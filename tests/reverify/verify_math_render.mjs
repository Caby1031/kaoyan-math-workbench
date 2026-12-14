/**
 * Independent pure-Node regression checks for C1 (infinite-loop timeout) & R7-4 (array preamble).
 * Run: node --test verify_math_render.mjs
 */

import test from "node:test";
import assert from "node:assert/strict";
import cp from "node:child_process";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_TARGET = path.resolve(SCRIPT_DIR, "..", "..");
const WORKBENCH_DIR = path.resolve(process.env.WORKBENCH_DIR || DEFAULT_TARGET);
const MATH_URL = pathToFileURL(path.join(WORKBENCH_DIR, "web", "math-render.js")).href;
const { renderMathHtml } = await import(MATH_URL);

function runWithTimeout(inputText, timeoutMs = 1500) {
  const code = `
    import { renderMathHtml } from ${JSON.stringify(MATH_URL)};
    const html = renderMathHtml(${JSON.stringify(inputText)});
    process.stdout.write(JSON.stringify({ html }));
  `;
  const res = cp.spawnSync(process.execPath, ["--input-type=module", "-e", code], {
    timeout: timeoutMs,
    encoding: "utf8",
  });
  assert.notEqual(
    res.error && res.error.code,
    "ETIMEDOUT",
    `渲染在 ${timeoutMs}ms 内超时（疑似死循环）：${inputText}`
  );
  assert.equal(res.status, 0, `渲染进程异常退出 status=${res.status}, stderr=${res.stderr}`);
  return JSON.parse(res.stdout).html;
}

test("C1: 块级公式末尾孤立反斜杠 $$x\\$$ 在 1.5s 内结束不死循环", () => {
  const html = runWithTimeout("$$x\\$$");
  assert.ok(html.includes('class="math-block"'), `缺少 math-block：${html}`);
});

test("C1: 仅含反斜杠 $$\\$$ 与混合后缀 $$a + b\\$$ tail 不卡死且保留正文", () => {
  const onlySlash = runWithTimeout("$$\\$$");
  assert.ok(onlySlash.includes('class="math-block"'));
  const mixed = runWithTimeout("$$a + b\\$$ tail");
  assert.ok(mixed.includes('class="math-block"'));
  assert.ok(mixed.includes("tail"), `后缀正文丢失：${mixed}`);
});

test("C1: 行内含反斜杠与未闭合花括号 $a\\frac{1}{\\$ 与 $\\frac{1}{a\\}$ 不卡死", () => {
  const h1 = runWithTimeout("$a\\frac{1}{\\$");
  assert.equal(typeof h1, "string");
  const h2 = runWithTimeout("$\\frac{1}{a\\}$");
  assert.equal(typeof h2, "string");
});

test("C1: 末尾反斜杠携带 XSS 载荷 $$<img src=x onerror=alert(1)>\\$$ 不卡死且彻底转义", () => {
  const html = runWithTimeout("$$<img src=x onerror=alert(1)>\\$$");
  assert.ok(!html.includes("<img"), `存在未转义 <img：${html}`);
  assert.ok(!html.includes("onerror="), `存在未转义 onerror=：${html}`);
});

test("R7-4: \\begin{array}{cc} 不把列声明 cc 渲染进首格，且不吞掉 \\end{array} 后的 {kept}", () => {
  const html = renderMathHtml("$$\\begin{array}{cc} a & b \\\\ c & d \\end{array}{kept}$$");
  assert.ok(html.includes("m-array"), `缺少 m-array：${html}`);
  assert.ok(html.includes("kept"), `吞掉了 \\end{array} 后的 {kept}：${html}`);
  const firstCell = html.match(/<span class="m-cell">([\s\S]*?)<\/span>/);
  assert.ok(firstCell, `未找到首格 m-cell：${html}`);
  assert.ok(!firstCell[1].includes("cc"), `列声明 cc 误渲染进首格：${firstCell[1]}`);
});

test("R7-4: \\begin{array}{|c|l|} 正确跳过带竖线的列声明", () => {
  const html = renderMathHtml("$$\\begin{array}{|c|l|} 1 & 2 \\\\ 3 & 4 \\end{array} + x$$");
  const firstCell = html.match(/<span class="m-cell">([\s\S]*?)<\/span>/);
  assert.ok(firstCell, `未找到首格 m-cell：${html}`);
  assert.ok(!firstCell[1].includes("|c|l|"), `列声明 |c|l| 误渲染进首格：${firstCell[1]}`);
  assert.ok(html.includes("+") && html.includes("x"), `后续 + x 丢失：${html}`);
});

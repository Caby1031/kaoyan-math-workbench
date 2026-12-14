/**
 * 数学公式渲染器与 XSS 防护回归测试（Node 内置 node:test，零第三方依赖）。
 * 运行：node --test tests/test_math_render.mjs
 */

import test from "node:test";
import assert from "node:assert/strict";

import { renderMathHtml, escapeHtml, MATH_SNIPPETS } from "../web/math-render.js";

const has = (html, fragment) => assert.ok(html.includes(fragment), `期望输出包含 ${fragment}，实际：${html}`);
const hasNot = (html, fragment) => assert.ok(!html.includes(fragment), `输出不应包含 ${fragment}，实际：${html}`);

test("escapeHtml 严格转义五个危险字符", () => {
  assert.equal(escapeHtml(`&<>"'`), "&amp;&lt;&gt;&quot;&#39;");
});

test("escapeHtml 额外转义等号，杜绝事件属性赋值串残留", () => {
  assert.equal(escapeHtml("onerror=alert(1)"), "onerror&#61;alert(1)");
  hasNot(escapeHtml("onload=x"), "onload=");
});

test("escapeHtml 容忍 null / undefined / 数字", () => {
  assert.equal(escapeHtml(null), "");
  assert.equal(escapeHtml(undefined), "");
  assert.equal(escapeHtml(42), "42");
});

test("空输入返回空字符串且不抛异常", () => {
  assert.equal(renderMathHtml(""), "");
  assert.equal(renderMathHtml(null), "");
  assert.equal(renderMathHtml(undefined), "");
});

test("行内公式渲染为 math-inline", () => {
  const html = renderMathHtml("极限 $\\lim_{x \\to 0} f(x)$ 存在");
  has(html, '<span class="math-inline">');
  has(html, "极限 ");
  has(html, " 存在");
});

test("块级公式渲染为 math-block", () => {
  const html = renderMathHtml("推导如下：$$\\frac{a}{b} = c$$ 完毕");
  has(html, '<div class="math-block">');
  has(html, "推导如下：");
  has(html, " 完毕");
});

test("同一文本中多段行内与块级公式混排", () => {
  const html = renderMathHtml("设 $a_1$ 与 $a_2$，则 $$a_1 + a_2 = 0$$ 成立");
  assert.equal((html.match(/math-inline/g) || []).length, 2);
  assert.equal((html.match(/math-block/g) || []).length, 1);
});

test("纯文本中的换行转为 br", () => {
  const html = renderMathHtml("第一行\n第二行\r\n第三行");
  assert.equal((html.match(/<br>/g) || []).length, 2);
  has(html, "第一行");
  has(html, "第三行");
});

test("frac 渲染为分子分母结构", () => {
  const html = renderMathHtml("$\\frac{a}{b}$");
  has(html, '<span class="m-frac">');
  has(html, '<span class="m-num">');
  has(html, '<span class="m-den">');
});

test("嵌套 frac 与 sqrt 组合", () => {
  const html = renderMathHtml("$\\frac{\\sqrt{x}}{\\frac{1}{2}}$");
  has(html, "m-frac");
  has(html, "m-sqrt");
  assert.equal((html.match(/m-frac/g) || []).length, 2);
});

test("sqrt 与 n 次根式", () => {
  const simple = renderMathHtml("$\\sqrt{x}$");
  has(simple, '<span class="m-sqrt">');
  has(simple, '<span class="m-root-sign">√</span>');
  has(simple, '<span class="m-radicand">');
  const indexed = renderMathHtml("$\\sqrt[3]{x}$");
  has(indexed, '<span class="m-root-index">');
  has(indexed, "3");
});

test("定积分上下限渲染为上下标", () => {
  const html = renderMathHtml("$\\int_0^1 x dx$");
  has(html, '<span class="m-bigop">');
  has(html, "∫");
  has(html, '<sub class="m-sub">');
  has(html, '<sup class="m-sup">');
});

test("二重积分与曲线积分符号", () => {
  has(renderMathHtml("$\\iint_D f d\\sigma$"), "∬");
  has(renderMathHtml("$\\iiint f$"), "∭");
  has(renderMathHtml("$\\oint f$"), "∮");
});

test("求和与求积极限堆叠在算子上下", () => {
  const sum = renderMathHtml("$\\sum_{i=1}^{n} a_i$");
  has(sum, "m-bigop-display");
  has(sum, "∑");
  has(sum, '<span class="m-over">');
  has(sum, '<span class="m-under">');
  has(renderMathHtml("$\\prod_{i=1}^{n} a_i$"), "∏");
});

test("lim 渲染为正体算子并带下限", () => {
  const html = renderMathHtml("$\\lim_{x \\to 0} \\frac{\\sin x}{x}$");
  has(html, "m-bigop-display");
  has(html, ">lim<");
  has(html, "→");
  has(html, "m-fn");
});

test("上下标支持花括号与单字符", () => {
  has(renderMathHtml("$x^{2}$"), '<sup class="m-sup">');
  has(renderMathHtml("$x^2$"), '<sup class="m-sup">');
  has(renderMathHtml("$a_{n}$"), '<sub class="m-sub">');
  has(renderMathHtml("$a_n$"), '<sub class="m-sub">');
});

test("希腊字母小写与大写", () => {
  const lower = renderMathHtml("$\\alpha + \\beta + \\lambda + \\omega$");
  for (const glyph of ["α", "β", "λ", "ω"]) has(lower, glyph);
  const upper = renderMathHtml("$\\Delta \\Sigma \\Pi \\Omega \\Theta \\Lambda \\Phi \\Psi$");
  for (const glyph of ["Δ", "Σ", "Π", "Ω", "Θ", "Λ", "Φ", "Ψ"]) has(upper, glyph);
});

test("关系与运算符号", () => {
  const html = renderMathHtml("$\\le \\ge \\ne \\infty \\to \\rightarrow \\Rightarrow \\leftrightarrow \\approx \\equiv \\pm \\mp \\cdot \\times \\div \\partial \\nabla \\in \\notin \\subset \\subseteq \\cup \\cap \\forall \\exists \\perp \\parallel \\angle \\cdots \\ldots \\vdots$");
  for (const glyph of ["≤", "≥", "≠", "∞", "→", "⇒", "↔", "≈", "≡", "±", "∓", "⋅", "×", "÷", "∂", "∇", "∈", "∉", "⊂", "⊆", "∪", "∩", "∀", "∃", "⊥", "∥", "∠", "⋯", "…", "⋮"]) {
    has(html, glyph);
  }
});

test("常见函数渲染为正体", () => {
  const html = renderMathHtml("$\\sin x + \\cos x + \\tan x + \\ln x + \\log x + \\exp x + \\det A + \\max + \\min + \\sup + \\inf$");
  for (const name of ["sin", "cos", "tan", "ln", "log", "exp", "det", "max", "min", "sup", "inf"]) {
    has(html, `<span class="m-fn">${name}</span>`);
  }
});

test("反三角函数与双曲函数", () => {
  has(renderMathHtml("$\\arcsin x$"), "arcsin");
  has(renderMathHtml("$\\arctan x$"), "arctan");
  has(renderMathHtml("$\\cot x$"), "cot");
});

test("修饰符号 vec bar hat tilde overline", () => {
  has(renderMathHtml("$\\vec{a}$"), "m-accent-vec");
  has(renderMathHtml("$\\bar{x}$"), "m-accent");
  has(renderMathHtml("$\\hat{x}$"), "m-accent");
  has(renderMathHtml("$\\tilde{x}$"), "m-accent");
  has(renderMathHtml("$\\overline{A}$"), "m-accent");
});

test("mathbb 黑板体与 text 正体", () => {
  has(renderMathHtml("$\\mathbb{R}$"), "ℝ");
  has(renderMathHtml("$\\mathbb{N}$"), "ℕ");
  has(renderMathHtml("$\\mathbb{Z}$"), "ℤ");
  const text = renderMathHtml("$\\text{其中 } x > 0$");
  has(text, '<span class="m-text">');
  has(text, "其中");
});

test("pmatrix 二阶矩阵渲染为行列结构", () => {
  const html = renderMathHtml(String.raw`$\begin{pmatrix} a & b \\ c & d \end{pmatrix}$`);
  has(html, '<span class="m-matrix m-pmatrix">');
  assert.equal((html.match(/m-row/g) || []).length, 2);
  assert.equal((html.match(/m-cell/g) || []).length, 4);
  has(html, '<span class="m-delim m-delim-left">(</span>');
  has(html, '<span class="m-delim m-delim-right">)</span>');
});

test("bmatrix 三阶矩阵使用方括号", () => {
  const html = renderMathHtml(String.raw`$\begin{bmatrix} 1 & 0 & 0 \\ 0 & 1 & 0 \\ 0 & 0 & 1 \end{bmatrix}$`);
  has(html, "m-bmatrix");
  assert.equal((html.match(/m-row/g) || []).length, 3);
  assert.equal((html.match(/m-cell/g) || []).length, 9);
  has(html, ">[</span>");
  has(html, ">]</span>");
});

test("矩阵单元格内可含公式", () => {
  const html = renderMathHtml(String.raw`$\begin{pmatrix} \frac{1}{2} & \sqrt{2} \\ 0 & 1 \end{pmatrix}$`);
  has(html, "m-frac");
  has(html, "m-sqrt");
});

test("转义美元符号输出字面量而不进入公式", () => {
  const html = renderMathHtml("价格为 \\$100 元");
  has(html, "$100");
  hasNot(html, "math-inline");
});

test("未闭合的行内美元符号按纯文本保留", () => {
  const html = renderMathHtml("价格 $100 起");
  has(html, "$100");
  hasNot(html, "math-inline");
});

test("未闭合的块级美元符号不崩溃且保留正文", () => {
  const html = renderMathHtml("前缀 $$\\frac{a}{b} 没有结束");
  has(html, "前缀");
  has(html, "没有结束");
  hasNot(html, "math-block");
});

test("金额型文本不会被误判为公式", () => {
  const html = renderMathHtml("预算 $5 和 $10 两档");
  hasNot(html, "math-inline");
  has(html, "$5");
  has(html, "$10");
});

test("以空格结尾的 TeX 公式仍正常渲染（填空题干）", () => {
  const html = renderMathHtml("则 $\\mathrm{Cov}(X, Y) = $ ______");
  has(html, "math-inline");
  has(html, "m-text");
  has(html, "Cov");
  hasNot(html, "$\\mathrm");
});

test("以空格开头的 TeX 公式仍正常渲染", () => {
  const html = renderMathHtml("$ \\frac{1}{2} $");
  has(html, "math-inline");
  has(html, "m-frac");
});

test("mathrm 渲染为正体而非斜体变量", () => {
  const html = renderMathHtml("$\\mathrm{d}x$");
  has(html, '<span class="m-text">d</span>');
});

test("未知命令安全降级为原样文本且不截断正文", () => {
  const html = renderMathHtml("$\\unknowncmd{x} + y$ 后缀文本");
  has(html, "m-unknown");
  has(html, "unknowncmd");
  has(html, "后缀文本");
  has(html, "math-inline");
});

test("未知命令无参数时同样安全", () => {
  const html = renderMathHtml("$\\weird$");
  has(html, "weird");
  has(html, "m-unknown");
});

test("XSS：script 标签被彻底转义", () => {
  const html = renderMathHtml("<script>alert(1)</script>");
  hasNot(html, "<script");
  hasNot(html, "</script>");
  has(html, "&lt;script&gt;");
});

test("XSS：img onerror 载荷被彻底转义", () => {
  const html = renderMathHtml("<img src=x onerror=alert(1)>");
  hasNot(html, "<img");
  hasNot(html, "onerror=");
  has(html, "&lt;img");
});

test("XSS：公式内 text 中的 svg onload 载荷被彻底转义", () => {
  const html = renderMathHtml("$\\text{<svg onload=alert(1)>}$");
  hasNot(html, "<svg");
  hasNot(html, "onload=");
  has(html, "&lt;svg");
});

test("XSS：公式内直接注入标签与事件属性", () => {
  const html = renderMathHtml("$<img src=x onerror=alert(1)>$");
  hasNot(html, "<img");
  hasNot(html, "onerror=");
});

test("XSS：块级公式内注入 script", () => {
  const html = renderMathHtml("$$<script>alert(1)</script>$$");
  hasNot(html, "<script");
  hasNot(html, "</script>");
  has(html, "&lt;");
  has(html, "&gt;");
});

test("XSS：属性引号注入被转义", () => {
  const html = renderMathHtml(`" onmouseover="alert(1)`);
  hasNot(html, `" onmouseover="`);
  has(html, "&quot;");
});

test("XSS：单引号与 & 也被转义", () => {
  const html = renderMathHtml(`' & < > "`);
  has(html, "&#39;");
  has(html, "&amp;");
  has(html, "&lt;");
  has(html, "&gt;");
  has(html, "&quot;");
});

test("XSS：javascript: 链接文本不会形成标签", () => {
  const html = renderMathHtml("<a href=javascript:alert(1)>x</a>");
  hasNot(html, "<a ");
  has(html, "&lt;a ");
});

test("渲染器不依赖 DOM，可在 Node 中直接运行", () => {
  assert.equal(typeof globalThis.document, "undefined");
  assert.equal(typeof globalThis.window, "undefined");
  assert.equal(typeof renderMathHtml, "function");
});

test("MATH_SNIPPETS 提供规格要求的快捷符号", () => {
  assert.ok(Array.isArray(MATH_SNIPPETS));
  assert.ok(MATH_SNIPPETS.length >= 14);
  for (const snippet of MATH_SNIPPETS) {
    assert.equal(typeof snippet.label, "string");
    assert.equal(typeof snippet.insert, "string");
    assert.equal(typeof snippet.caret, "number");
    assert.ok(snippet.caret >= 0 && snippet.caret <= snippet.insert.length);
  }
  const inserts = MATH_SNIPPETS.map((item) => item.insert).join("|");
  for (const required of ["\\frac{}{}", "^{}", "_{}", "\\sqrt{}", "\\int_{}^{}", "\\lim_{x \\to 0}",
    "\\sum_{i=1}^{n}", "\\infty", "\\le", "\\ge", "\\ne", "\\alpha", "\\lambda", "\\begin{pmatrix}"]) {
    assert.ok(inserts.includes(required), `快捷符号缺少 ${required}`);
  }
});

test("快捷符号插入后可被正确渲染", () => {
  for (const snippet of MATH_SNIPPETS) {
    const html = renderMathHtml(`$${snippet.insert}$`);
    assert.equal(typeof html, "string");
    hasNot(html, "<script");
  }
});

test("纯文本与 Unicode 数学表达无缝混排", () => {
  const html = renderMathHtml("已知 α → 0 时，$\\frac{\\sin \\alpha}{\\alpha} \\to 1$，故极限为 1。");
  has(html, "α → 0");
  has(html, "math-inline");
  has(html, "故极限为 1。");
});

test("left right 自适应括号", () => {
  const html = renderMathHtml("$\\left( \\frac{a}{b} \\right)$");
  assert.equal((html.match(/m-delim/g) || []).length, 2);
  has(html, "m-frac");
});

test("花括号分组与转义字符", () => {
  const grouped = renderMathHtml("$x^{2n+1}$");
  has(grouped, '<sup class="m-sup">');
  const html = renderMathHtml("$\\{x \\mid x > 0\\}$");
  has(html, "{");
  has(html, "}");
});

test("长文本与大量公式不抛异常", () => {
  const long = Array.from({ length: 200 }, (_, i) => `第 ${i} 项 $x_{${i}}^{2}$`).join("\n");
  const html = renderMathHtml(long);
  assert.ok(html.length > long.length);
  assert.equal((html.match(/math-inline/g) || []).length, 200);
});

test("C1 回归：块级公式末尾孤立反斜杠不陷入死循环", { timeout: 2000 }, () => {
  const html = renderMathHtml("$$x\\$$");
  has(html, "math-block");
  has(html, "\\");
});

test("C1 回归：行内公式末尾孤立反斜杠不陷入死循环", { timeout: 2000 }, () => {
  const html = renderMathHtml("$x\\$");
  assert.equal(typeof html, "string");
});

test("C1 回归：未闭合行内公式含转义美元与未闭合分式安全降级", { timeout: 2000 }, () => {
  const html = renderMathHtml("$a\\frac{1}{\\$");
  assert.equal(typeof html, "string");
  has(html, "a");
});

test("C1 回归：纯文本末尾反斜杠安全", { timeout: 2000 }, () => {
  const html = renderMathHtml("结尾反斜杠 \\");
  has(html, "\\");
});

test("R7.4 回归：array 列声明不进入首格且保留后续文本", () => {
  const html = renderMathHtml(String.raw`$\begin{array}{cc} a & b \\ c & d \end{array}$ 后续文本`);
  has(html, "m-array");
  assert.equal((html.match(/m-row/g) || []).length, 2);
  assert.equal((html.match(/m-cell/g) || []).length, 4);
  hasNot(html, "{cc}");
  hasNot(html, ">cc<");
  has(html, "后续文本");
});

test("R7.4 回归：array 无列声明时仍正常", () => {
  const html = renderMathHtml(String.raw`$\begin{array} a & b \end{array}$`);
  assert.equal((html.match(/m-cell/g) || []).length, 2);
});

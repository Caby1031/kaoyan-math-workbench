/**
 * 零依赖、防 XSS 的考研数学公式渲染器。
 *
 * 设计约束：
 * - 纯 ES Module，零 window / document 依赖，浏览器与 Node 单测均可直接导入；
 * - 任何用户输入（含公式内部文本）都必须先经 escapeHtml 转义，严禁原样拼入标签或属性；
 * - 未闭合的 $ 与未收录的 \command 一律安全降级为纯文本，绝不抛异常、不截断正文。
 */

const UPPER_MAP = {
  Gamma: "Γ", Delta: "Δ", Theta: "Θ", Lambda: "Λ", Xi: "Ξ", Pi: "Π",
  Sigma: "Σ", Upsilon: "Υ", Phi: "Φ", Psi: "Ψ", Omega: "Ω",
};

const GREEK_MAP = {
  alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ϵ", varepsilon: "ε",
  zeta: "ζ", eta: "η", theta: "θ", vartheta: "ϑ", iota: "ι", kappa: "κ",
  lambda: "λ", mu: "μ", nu: "ν", xi: "ξ", omicron: "ο", pi: "π", varpi: "ϖ",
  rho: "ρ", varrho: "ϱ", sigma: "σ", varsigma: "ς", tau: "τ", upsilon: "υ",
  phi: "φ", varphi: "φ", chi: "χ", psi: "ψ", omega: "ω",
};

const SYMBOL_MAP = {
  to: "→", rightarrow: "→", Rightarrow: "⇒", longrightarrow: "⟶",
  leftarrow: "←", Leftarrow: "⇐", longleftarrow: "⟵",
  leftrightarrow: "↔", Leftrightarrow: "⇔", longleftrightarrow: "⟷",
  mapsto: "↦", uparrow: "↑", downarrow: "↓",
  infty: "∞", infinity: "∞",
  le: "≤", leq: "≤", leqslant: "⩽", ge: "≥", geq: "≥", geqslant: "⩾",
  ne: "≠", neq: "≠", approx: "≈", equiv: "≡", sim: "∼", simeq: "≃",
  cong: "≅", propto: "∝", ll: "≪", gg: "≫",
  pm: "±", mp: "∓", cdot: "⋅", ast: "∗", star: "⋆", circ: "∘", bullet: "∙",
  times: "×", div: "÷", oplus: "⊕", otimes: "⊗", odot: "⊙",
  partial: "∂", nabla: "∇", prime: "′", degree: "°",
  in: "∈", notin: "∉", ni: "∋", subset: "⊂", subseteq: "⊆",
  supset: "⊃", supseteq: "⊇", cup: "∪", cap: "∩",
  emptyset: "∅", varnothing: "∅", setminus: "∖",
  forall: "∀", exists: "∃", nexists: "∄",
  perp: "⊥", parallel: "∥", angle: "∠", triangle: "△",
  wedge: "∧", vee: "∨", land: "∧", lor: "∨", neg: "¬", lnot: "¬",
  cdots: "⋯", ldots: "…", dots: "…", vdots: "⋮", ddots: "⋱",
  colon: "∶", because: "∵", therefore: "∴",
  aleph: "ℵ", hbar: "ℏ", ell: "ℓ", Re: "ℜ", Im: "ℑ",
  quad: "\u2003", qquad: "\u2003\u2003",
};

const FUNCTION_SET = new Set([
  "sin", "cos", "tan", "cot", "sec", "csc",
  "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh", "coth",
  "ln", "log", "lg", "exp", "det", "dim", "ker", "deg", "gcd", "arg", "Pr",
  "max", "min", "sup", "inf",
]);

// display = true 时上下限堆叠在算子正上/正下（求和、求积、极限）
const BIG_OPS = {
  int: { glyph: "∫", display: false },
  iint: { glyph: "∬", display: false },
  iiint: { glyph: "∭", display: false },
  oint: { glyph: "∮", display: false },
  sum: { glyph: "∑", display: true },
  prod: { glyph: "∏", display: true },
  lim: { glyph: "lim", display: true },
  limsup: { glyph: "lim sup", display: true },
  liminf: { glyph: "lim inf", display: true },
  bigcup: { glyph: "⋃", display: true },
  bigcap: { glyph: "⋂", display: true },
};

const ACCENTS = {
  vec: "→", bar: "‾", overline: "‾", hat: "^", widehat: "^",
  tilde: "~", widetilde: "~", dot: "˙", ddot: "¨", check: "ˇ",
};

const MATRIX_ENVS = {
  matrix: ["", ""],
  pmatrix: ["(", ")"],
  bmatrix: ["[", "]"],
  Bmatrix: ["{", "}"],
  vmatrix: ["|", "|"],
  Vmatrix: ["‖", "‖"],
  cases: ["{", ""],
  array: ["", ""],
};

const BLACKBOARD = {
  R: "ℝ", N: "ℕ", Z: "ℤ", Q: "ℚ", C: "ℂ", P: "ℙ",
};

const LITERAL_ESCAPES = {
  "{": "{", "}": "}", "$": "$", "%": "%", "&": "&",
  "#": "#", "_": "_", "|": "|",
};

const SPACING = {
  ",": '<span class="m-space m-space-thin"></span>',
  ":": '<span class="m-space m-space-med"></span>',
  ";": '<span class="m-space m-space-med"></span>',
  "!": "",
  " ": '<span class="m-space m-space-thin"></span>',
};

/**
 * 严格转义用户文本。除 & < > " ' 之外，还转义 =（&#61;）：
 * 这样即使载荷形如 onload=alert(1)，输出中也不会残留可被浏览器识别的属性赋值串，
 * 同时字符引用在文本节点里仍渲染为原本的等号。
 */
export function escapeHtml(value) {
  return String(value === null || value === undefined ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;")
    .replace(/=/g, "&#61;");
}

function renderPlainText(text) {
  return escapeHtml(text).replace(/\r\n|\r|\n/g, "<br>");
}

function isLetter(ch) {
  return ch !== undefined && /[A-Za-z]/.test(ch);
}

function skipSpace(state) {
  while (state.i < state.src.length && /\s/.test(state.src[state.i])) state.i += 1;
}

/**
 * 行内 $...$ 的结束位置：不跨行。
 * 为防止把「$5 和 $10」这类金额文本误判为公式，空白开头/结尾的候选默认拒绝；
 * 但候选内含 TeX 标记（\ ^ _ { }）时说明确为公式，即使带空格也接受，
 * 例如填空题干里的 $\mathrm{Cov}(X, Y) = $。
 */
function findInlineEnd(src, start) {
  if (start >= src.length) return -1;
  for (let i = start; i < src.length; i += 1) {
    const ch = src[i];
    if (ch === "\\" && src[i + 1] === "$") { i += 1; continue; }
    if (ch === "\n") return -1;
    if (ch === "$") {
      if (i === start) return -1;
      const inner = src.slice(start, i);
      const texish = /[\\^_{}]/.test(inner);
      if (!texish && (/\s/.test(src[start]) || /\s/.test(src[i - 1]))) return -1;
      return i;
    }
  }
  return -1;
}

/**
 * 把含 $...$ / $$...$$ 的文本渲染为安全 HTML。
 * 公式外的普通文本仅做转义，并把换行转为 <br>。
 */
export function renderMathHtml(text) {
  const src = String(text === null || text === undefined ? "" : text);
  let html = "";
  let plain = "";
  let i = 0;

  const flush = () => {
    if (plain) {
      html += renderPlainText(plain);
      plain = "";
    }
  };

  while (i < src.length) {
    const ch = src[i];
    if (ch === "\\" && src[i + 1] === "$") {
      plain += "$";
      i += 2;
      continue;
    }
    if (ch !== "$") {
      plain += ch;
      i += 1;
      continue;
    }
    if (src[i + 1] === "$") {
      const end = src.indexOf("$$", i + 2);
      if (end !== -1) {
        flush();
        html += `<div class="math-block">${renderMathFragment(src.slice(i + 2, end))}</div>`;
        i = end + 2;
        continue;
      }
      plain += src.slice(i);
      i = src.length;
      continue;
    }
    const end = findInlineEnd(src, i + 1);
    if (end !== -1) {
      flush();
      html += `<span class="math-inline">${renderMathFragment(src.slice(i + 1, end))}</span>`;
      i = end + 1;
      continue;
    }
    plain += "$";
    i += 1;
  }
  flush();
  return html;
}

function renderMathFragment(src) {
  const state = { src, i: 0 };
  return parseSequence(state, "");
}

function parseSequence(state, terminators) {
  let out = "";
  while (state.i < state.src.length) {
    const ch = state.src[state.i];
    if (terminators.indexOf(ch) !== -1) break;
    if (ch === "\\") { out += parseCommand(state); continue; }
    if (ch === "{") {
      state.i += 1;
      const inner = parseSequence(state, "}");
      if (state.src[state.i] === "}") state.i += 1;
      out += inner;
      continue;
    }
    if (ch === "^" || ch === "_") { out += parseScript(state); continue; }
    if (ch === "&") {
      state.i += 1;
      out += '<span class="m-space m-space-med"></span>';
      continue;
    }
    if (isLetter(ch)) {
      let run = "";
      while (state.i < state.src.length && isLetter(state.src[state.i])) {
        run += state.src[state.i];
        state.i += 1;
      }
      out += `<span class="m-var">${escapeHtml(run)}</span>`;
      continue;
    }
    if (/\s/.test(ch)) {
      skipSpace(state);
      out += " ";
      continue;
    }
    state.i += 1;
    out += escapeHtml(ch);
  }
  return out;
}

function parseScript(state) {
  const ch = state.src[state.i];
  state.i += 1;
  const content = readGroup(state);
  return ch === "^"
    ? `<sup class="m-sup">${content}</sup>`
    : `<sub class="m-sub">${content}</sub>`;
}

function readGroup(state) {
  skipSpace(state);
  const ch = state.src[state.i];
  if (ch === "{") {
    state.i += 1;
    const inner = parseSequence(state, "}");
    if (state.src[state.i] === "}") state.i += 1;
    return inner;
  }
  if (ch === "\\") return parseCommand(state);
  if (ch === undefined) return "";
  state.i += 1;
  return escapeHtml(ch);
}

function readRawGroup(state) {
  skipSpace(state);
  if (state.src[state.i] !== "{") return "";
  const end = findMatchingBrace(state.src, state.i);
  if (end === -1) {
    const raw = state.src.slice(state.i + 1);
    state.i = state.src.length;
    return raw;
  }
  const raw = state.src.slice(state.i + 1, end);
  state.i = end + 1;
  return raw;
}

function readOptional(state) {
  skipSpace(state);
  if (state.src[state.i] !== "[") return null;
  const start = state.i + 1;
  const end = state.src.indexOf("]", start);
  if (end === -1) {
    state.i = state.src.length;
    return state.src.slice(start);
  }
  state.i = end + 1;
  return state.src.slice(start, end);
}

function parseCommand(state) {
  const start = state.i;
  state.i += 1;
  const ch = state.src[state.i];
  if (ch === undefined) {
    // 末尾孤立反斜杠：游标已推到末尾，绝不能回退，否则外层循环无限重入卡死页面
    return escapeHtml("\\");
  }
  if (!isLetter(ch)) {
    state.i += 1;
    if (ch === "\\") return '<span class="m-newline"></span><br>';
    if (Object.prototype.hasOwnProperty.call(LITERAL_ESCAPES, ch)) return escapeHtml(LITERAL_ESCAPES[ch]);
    if (Object.prototype.hasOwnProperty.call(SPACING, ch)) return SPACING[ch];
    return escapeHtml(ch);
  }

  let name = "";
  while (state.i < state.src.length && isLetter(state.src[state.i])) {
    name += state.src[state.i];
    state.i += 1;
  }

  if (name === "frac" || name === "dfrac" || name === "tfrac" || name === "cfrac") {
    const num = readGroup(state);
    const den = readGroup(state);
    return `<span class="m-frac"><span class="m-num">${num}</span><span class="m-den">${den}</span></span>`;
  }

  if (name === "sqrt") {
    const index = readOptional(state);
    const radicand = readGroup(state);
    const indexHtml = index
      ? `<span class="m-root-index">${renderMathFragment(index)}</span>`
      : "";
    return `<span class="m-sqrt">${indexHtml}<span class="m-root-sign">√</span>`
      + `<span class="m-radicand">${radicand}</span></span>`;
  }

  if (name === "begin") {
    const env = readRawGroup(state).trim();
    if (Object.prototype.hasOwnProperty.call(MATRIX_ENVS, env)) {
      return parseEnvironment(state, env);
    }
    return unknownCommand(state, start, `\\begin{${env}}`);
  }

  if (name === "end") {
    const env = readRawGroup(state).trim();
    return "";
  }

  if (name === "text" || name === "mbox" || name === "textrm" || name === "operatorname") {
    skipSpace(state);
    const inner = state.src[state.i] === "{" ? escapeHtml(readRawGroup(state)) : readGroup(state);
    return `<span class="m-text">${inner}</span>`;
  }

  if (name === "mathrm" || name === "rm") {
    skipSpace(state);
    const inner = state.src[state.i] === "{" ? escapeHtml(readRawGroup(state)) : readGroup(state);
    return `<span class="m-text">${inner}</span>`;
  }

  if (name === "mathbf" || name === "bf" || name === "boldsymbol") {
    return `<span class="m-bold">${readGroup(state)}</span>`;
  }

  if (name === "mathbb") {
    const raw = readRawGroup(state).trim();
    const glyph = BLACKBOARD[raw];
    return glyph
      ? `<span class="m-bb">${escapeHtml(glyph)}</span>`
      : `<span class="m-bb">${renderMathFragment(raw)}</span>`;
  }

  if (Object.prototype.hasOwnProperty.call(ACCENTS, name)) {
    const inner = readGroup(state);
    const glyph = ACCENTS[name];
    if (name === "vec") {
      return `<span class="m-accent m-accent-vec"><span class="m-accent-glyph">→</span><span class="m-accent-body">${inner}</span></span>`;
    }
    return `<span class="m-accent"><span class="m-accent-glyph">${escapeHtml(glyph)}</span><span class="m-accent-body">${inner}</span></span>`;
  }

  if (Object.prototype.hasOwnProperty.call(BIG_OPS, name)) {
    const spec = BIG_OPS[name];
    return parseBigOp(state, spec.glyph, spec.display);
  }

  if (name === "left" || name === "right") {
    skipSpace(state);
    const delim = state.src[state.i];
    if (delim === undefined) return "";
    if (delim === "\\") {
      state.i += 1;
      const next = state.src[state.i];
      state.i += 1;
      const glyph = next === "|" ? "‖" : escapeHtml(next === undefined ? "" : next);
      return `<span class="m-delim">${glyph}</span>`;
    }
    state.i += 1;
    if (delim === ".") return "";
    return `<span class="m-delim">${escapeHtml(delim)}</span>`;
  }

  if (FUNCTION_SET.has(name)) {
    return `<span class="m-fn">${escapeHtml(name)}</span>`;
  }

  if (Object.prototype.hasOwnProperty.call(GREEK_MAP, name)) {
    return `<span class="m-sym">${escapeHtml(GREEK_MAP[name])}</span>`;
  }
  if (Object.prototype.hasOwnProperty.call(UPPER_MAP, name)) {
    return `<span class="m-sym">${escapeHtml(UPPER_MAP[name])}</span>`;
  }
  if (Object.prototype.hasOwnProperty.call(SYMBOL_MAP, name)) {
    return `<span class="m-sym">${escapeHtml(SYMBOL_MAP[name])}</span>`;
  }

  return unknownCommand(state, start, `\\${name}`);
}

/**
 * 未收录命令的安全降级：连同紧随的花括号参数一起，按原样以转义文本显示，
 * 既不抛异常也不吞掉后续正文。
 */
function unknownCommand(state, start, fallbackText) {
  const saved = state.i;
  let consumed = fallbackText;
  for (let round = 0; round < 2; round += 1) {
    const probe = { src: state.src, i: state.i };
    skipSpace(probe);
    if (probe.src[probe.i] !== "{") break;
    const closeIndex = findMatchingBrace(state.src, probe.i);
    if (closeIndex === -1) break;
    consumed += state.src.slice(probe.i, closeIndex + 1);
    state.i = closeIndex + 1;
    if (round === 1) break;
  }
  if (!consumed) {
    state.i = saved;
    consumed = "\\命令";
  }
  return `<span class="m-unknown">${escapeHtml(consumed)}</span>`;
}

function findMatchingBrace(src, openIndex) {
  let depth = 0;
  for (let i = openIndex; i < src.length; i += 1) {
    const ch = src[i];
    if (ch === "\\") { i += 1; continue; }
    if (ch === "{") depth += 1;
    else if (ch === "}") {
      depth -= 1;
      if (depth === 0) return i;
    }
  }
  return -1;
}

function parseBigOp(state, glyph, display) {
  let under = null;
  let over = null;
  for (let round = 0; round < 2; round += 1) {
    skipSpace(state);
    const ch = state.src[state.i];
    if (ch === "_") {
      state.i += 1;
      under = readGroup(state);
    } else if (ch === "^") {
      state.i += 1;
      over = readGroup(state);
    } else {
      break;
    }
  }
  const glyphHtml = `<span class="m-glyph">${escapeHtml(glyph)}</span>`;
  const overHtml = over === null ? "" : `<span class="m-over">${over}</span>`;
  const underHtml = under === null ? "" : `<span class="m-under">${under}</span>`;
  if (under === null && over === null) {
    return `<span class="m-bigop${display ? " m-bigop-display" : ""}">${glyphHtml}</span>`;
  }
  if (display) {
    return `<span class="m-bigop m-bigop-display">${overHtml}${glyphHtml}${underHtml}</span>`;
  }
  const subHtml = under === null ? "" : `<sub class="m-sub">${under}</sub>`;
  const supHtml = over === null ? "" : `<sup class="m-sup">${over}</sup>`;
  return `<span class="m-bigop">${glyphHtml}${subHtml}${supHtml}</span>`;
}

function parseEnvironment(state, env) {
  // array 的列声明 {cc} 必须在截取正文之前跳过，否则会被渲染进首格并吞掉后续文本
  if (env === "array") skipArrayPreamble(state);
  const endTag = `\\end{${env}}`;
  const endIndex = state.src.indexOf(endTag, state.i);
  const raw = endIndex === -1 ? state.src.slice(state.i) : state.src.slice(state.i, endIndex);
  state.i = endIndex === -1 ? state.src.length : endIndex + endTag.length;

  const delims = MATRIX_ENVS[env] || ["", ""];
  const rowChunks = raw.split(/\\\\|\\cr/);
  const rows = [];
  for (const chunk of rowChunks) {
    const trimmed = chunk.trim();
    if (!trimmed) continue;
    const cells = trimmed.split("&").map((cell) => `<span class="m-cell">${renderMathFragment(cell.trim())}</span>`);
    rows.push(`<span class="m-row">${cells.join("")}</span>`);
  }
  const body = rows.length
    ? `<span class="m-matrix-body${env === "cases" ? " m-cases-body" : ""}">${rows.join("")}</span>`
    : "";
  const left = delims[0] ? `<span class="m-delim m-delim-left">${escapeHtml(delims[0])}</span>` : "";
  const right = delims[1] ? `<span class="m-delim m-delim-right">${escapeHtml(delims[1])}</span>` : "";
  return `<span class="m-matrix m-${env}">${left}${body}${right}</span>`;
}

function skipArrayPreamble(state) {
  skipSpace(state);
  if (state.src[state.i] === "{") readRawGroup(state);
}

/** 数学公式快捷符号栏模板：label 为按钮文字，insert 为插入内容，caret 为插入后光标偏移。 */
export const MATH_SNIPPETS = [
  { label: "分式", insert: "\\frac{}{}", caret: 6, hint: "\\frac{分子}{分母}" },
  { label: "上标", insert: "^{}", caret: 2, hint: "x^{2}" },
  { label: "下标", insert: "_{}", caret: 2, hint: "a_{n}" },
  { label: "根式", insert: "\\sqrt{}", caret: 6, hint: "\\sqrt{x} 或 \\sqrt[3]{x}" },
  { label: "定积分", insert: "\\int_{}^{}", caret: 6, hint: "\\int_{0}^{1}" },
  { label: "极限", insert: "\\lim_{x \\to 0}", caret: 14, hint: "\\lim_{x \\to 0}" },
  { label: "求和", insert: "\\sum_{i=1}^{n}", caret: 14, hint: "\\sum_{i=1}^{n}" },
  { label: "无穷", insert: "\\infty", caret: 6, hint: "\\infty" },
  { label: "小于等于", insert: "\\le", caret: 3, hint: "\\le" },
  { label: "大于等于", insert: "\\ge", caret: 3, hint: "\\ge" },
  { label: "不等于", insert: "\\ne", caret: 3, hint: "\\ne" },
  { label: "α", insert: "\\alpha", caret: 6, hint: "\\alpha" },
  { label: "λ", insert: "\\lambda", caret: 7, hint: "\\lambda" },
  { label: "2×2 矩阵", insert: "\\begin{pmatrix}  &  \\\\  &  \\end{pmatrix}", caret: 16, hint: "pmatrix / bmatrix" },
];

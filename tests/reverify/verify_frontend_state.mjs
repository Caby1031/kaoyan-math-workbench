/**
 * Independent pure-Node frontend state regression checks for R1, R2, R3, R4, R6, R7-1/2/3.
 * Uses an in-memory Mini-DOM + mock fetch + controllable timers (ZERO browser, ZERO network).
 * Run: node --test verify_frontend_state.mjs
 */

import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_TARGET = path.resolve(SCRIPT_DIR, "..", "..");
const WORKBENCH_DIR = path.resolve(process.env.WORKBENCH_DIR || DEFAULT_TARGET);
const INDEX_HTML_PATH = path.join(WORKBENCH_DIR, "web", "index.html");
const APP_JS_URL = pathToFileURL(path.join(WORKBENCH_DIR, "web", "app.js")).href;

const VOID_TAGS = new Set([
  "area", "base", "br", "col", "embed", "hr", "img", "input",
  "link", "meta", "param", "source", "track", "wbr",
]);

function todayISO() {
  const now = new Date();
  return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}

function shiftISO(iso, days) {
  const base = new Date(`${iso}T00:00:00`);
  base.setDate(base.getDate() + days);
  return new Date(base.getTime() - base.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}

function decodeEntities(str) {
  return String(str)
    .replace(/&#(\d+);/g, (_, d) => String.fromCharCode(Number(d)))
    .replace(/&#x([0-9a-fA-F]+);/g, (_, h) => String.fromCharCode(parseInt(h, 16)))
    .replace(/&quot;/g, '"')
    .replace(/&#39;|&apos;/g, "'")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&");
}

function camelToKebab(name) {
  return name.replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`);
}

function kebabToCamel(name) {
  return name.replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
}

class FakeEvent {
  constructor(type, { bubbles = false, cancelable = false, key = "", code = "" } = {}) {
    this.type = type;
    this.bubbles = bubbles;
    this.cancelable = cancelable;
    this.key = key;
    this.code = code;
    this.defaultPrevented = false;
    this.propagationStopped = false;
    this.target = null;
    this.currentTarget = null;
  }
  preventDefault() {
    if (this.cancelable) this.defaultPrevented = true;
  }
  stopPropagation() {
    this.propagationStopped = true;
  }
}

function setEventProp(event, prop, value) {
  if (!event || typeof event !== "object") return;
  try {
    event[prop] = value;
    if (event[prop] === value) return;
  } catch {
    // Native Event / CustomEvent defines getter-only target / currentTarget
  }
  try {
    Object.defineProperty(event, prop, {
      value,
      configurable: true,
      writable: true,
      enumerable: true,
    });
  } catch {
    // Non-configurable fallback: keep dispatching to listeners
  }
}

class FakeText {
  constructor(data, ownerDocument) {
    this.nodeType = 3;
    this.data = String(data);
    this.ownerDocument = ownerDocument;
    this.parentNode = null;
  }
  get textContent() {
    return this.data;
  }
  set textContent(v) {
    this.data = String(v ?? "");
  }
  remove() {
    if (this.parentNode) {
      const idx = this.parentNode.childNodes.indexOf(this);
      if (idx !== -1) this.parentNode.childNodes.splice(idx, 1);
      this.parentNode = null;
    }
  }
}

class FakeElement {
  constructor(tagName, ownerDocument) {
    this.nodeType = 1;
    this.tagName = tagName.toUpperCase();
    this.ownerDocument = ownerDocument;
    this.parentNode = null;
    this.childNodes = [];
    this._attrs = new Map();
    this._listeners = new Map();
    this._onclick = null;
    this._value = "";
    this._checked = false;
    this.style = {};
    this.selectionStart = 0;
    this.selectionEnd = 0;
    this.isContentEditable = false;

    this.classList = {
      add: (...tokens) => {
        const set = new Set(this.className.split(/\s+/).filter(Boolean));
        for (const t of tokens) if (t) set.add(t);
        this.className = Array.from(set).join(" ");
      },
      remove: (...tokens) => {
        const drop = new Set(tokens);
        const next = this.className.split(/\s+/).filter((t) => t && !drop.has(t));
        this.className = next.join(" ");
      },
      toggle: (token, force) => {
        const has = this.classList.contains(token);
        const want = force === undefined ? !has : Boolean(force);
        if (want && !has) this.classList.add(token);
        if (!want && has) this.classList.remove(token);
        return want;
      },
      contains: (token) => this.className.split(/\s+/).filter(Boolean).includes(token),
    };

    this.dataset = new Proxy(
      {},
      {
        get: (_, prop) => {
          if (typeof prop !== "string") return undefined;
          const attr = `data-${camelToKebab(prop)}`;
          return this._attrs.has(attr) ? this._attrs.get(attr) : undefined;
        },
        set: (_, prop, val) => {
          if (typeof prop !== "string") return false;
          this.setAttribute(`data-${camelToKebab(prop)}`, String(val));
          return true;
        },
        deleteProperty: (_, prop) => {
          if (typeof prop !== "string") return false;
          this.removeAttribute(`data-${camelToKebab(prop)}`);
          return true;
        },
        ownKeys: () => {
          const keys = [];
          for (const k of this._attrs.keys()) {
            if (k.startsWith("data-")) keys.push(kebabToCamel(k.slice(5)));
          }
          return keys;
        },
        getOwnPropertyDescriptor: (_, prop) => {
          if (typeof prop !== "string") return undefined;
          const attr = `data-${camelToKebab(prop)}`;
          if (!this._attrs.has(attr)) return undefined;
          return { enumerable: true, configurable: true, value: this._attrs.get(attr) };
        },
      }
    );
  }

  get id() {
    return this._attrs.get("id") || "";
  }
  set id(v) {
    this.setAttribute("id", String(v));
  }

  get className() {
    return this._attrs.get("class") || "";
  }
  set className(v) {
    if (v) this._attrs.set("class", String(v));
    else this._attrs.delete("class");
  }

  get hidden() {
    return this._attrs.has("hidden");
  }
  set hidden(v) {
    if (v) this._attrs.set("hidden", "");
    else this._attrs.delete("hidden");
  }

  get disabled() {
    return this._attrs.has("disabled");
  }
  set disabled(v) {
    if (v) this._attrs.set("disabled", "");
    else this._attrs.delete("disabled");
  }

  get checked() {
    return Boolean(this._checked);
  }
  set checked(v) {
    this._checked = Boolean(v);
    if (this._checked) this._attrs.set("checked", "");
    else this._attrs.delete("checked");
  }

  get value() {
    if (this.tagName === "SELECT") {
      const opts = this.querySelectorAll("option");
      if (opts.length === 0) return this._value;
      const match = opts.find((o) => o._optionValue() === this._value);
      if (match) return this._value;
      const sel = opts.find((o) => o.hasAttribute("selected"));
      return sel ? sel._optionValue() : opts[0]._optionValue();
    }
    return this._value;
  }
  set value(v) {
    this._value = v === null || v === undefined ? "" : String(v);
  }

  _optionValue() {
    return this._attrs.has("value") ? this._attrs.get("value") : this.textContent;
  }

  get children() {
    return this.childNodes.filter((n) => n.nodeType === 1);
  }
  get firstElementChild() {
    return this.children[0] || null;
  }

  get onclick() {
    return this._onclick;
  }
  set onclick(fn) {
    this._onclick = typeof fn === "function" ? fn : null;
  }

  getAttribute(name) {
    const key = String(name).toLowerCase();
    return this._attrs.has(key) ? this._attrs.get(key) : null;
  }
  setAttribute(name, val) {
    const key = String(name).toLowerCase();
    const str = val === undefined || val === null ? "" : String(val);
    this._attrs.set(key, str);
    if (key === "value" && (this.tagName === "INPUT" || this.tagName === "TEXTAREA")) {
      this._value = str;
    }
    if (key === "checked") this._checked = true;
  }
  removeAttribute(name) {
    const key = String(name).toLowerCase();
    this._attrs.delete(key);
    if (key === "checked") this._checked = false;
  }
  hasAttribute(name) {
    return this._attrs.has(String(name).toLowerCase());
  }

  get textContent() {
    return this.childNodes.map((n) => n.textContent).join("");
  }
  set textContent(v) {
    this.childNodes = [];
    const text = v === null || v === undefined ? "" : String(v);
    if (text) {
      const tn = new FakeText(text, this.ownerDocument);
      tn.parentNode = this;
      this.childNodes.push(tn);
    }
    if (this.tagName === "TEXTAREA") this._value = text;
  }

  get innerHTML() {
    return this.childNodes
      .map((n) => (n.nodeType === 3 ? n.data : n._outerHTML()))
      .join("");
  }
  set innerHTML(html) {
    this.childNodes = [];
    const nodes = parseFragment(String(html ?? ""), this.ownerDocument);
    for (const n of [...nodes]) this.appendChild(n);
    if (this.tagName === "TEXTAREA") {
      this._value = this.textContent;
    } else if (this.tagName === "SELECT") {
      const opts = this.querySelectorAll("option");
      const sel = opts.find((o) => o.hasAttribute("selected")) || opts[0];
      this._value = sel ? sel._optionValue() : "";
    }
  }

  _outerHTML() {
    const tag = this.tagName.toLowerCase();
    const attrs = Array.from(this._attrs.entries())
      .map(([k, v]) => (v === "" ? ` ${k}` : ` ${k}="${v}"`))
      .join("");
    if (VOID_TAGS.has(tag)) return `<${tag}${attrs}>`;
    return `<${tag}${attrs}>${this.innerHTML}</${tag}>`;
  }

  insertAdjacentHTML(position, html) {
    const nodes = parseFragment(String(html ?? ""), this.ownerDocument);
    if (position === "beforeend") {
      for (const n of [...nodes]) this.appendChild(n);
    } else if (position === "afterbegin") {
      for (let i = nodes.length - 1; i >= 0; i -= 1) {
        const n = nodes[i];
        n.parentNode = this;
        this.childNodes.unshift(n);
      }
    }
  }

  appendChild(node) {
    if (node.parentNode) node.remove();
    node.parentNode = this;
    this.childNodes.push(node);
    return node;
  }

  remove() {
    if (this.parentNode) {
      const idx = this.parentNode.childNodes.indexOf(this);
      if (idx !== -1) this.parentNode.childNodes.splice(idx, 1);
      this.parentNode = null;
    }
  }

  contains(other) {
    let cur = other;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }

  focus() {
    this.ownerDocument.activeElement = this;
    this.dispatchEvent(new FakeEvent("focus", { bubbles: false }));
  }

  setSelectionRange(start, end) {
    this.selectionStart = Number(start) || 0;
    this.selectionEnd = Number(end) || 0;
  }

  scrollIntoView() {}

  addEventListener(type, fn, opts) {
    if (typeof fn !== "function") return;
    const capture = typeof opts === "boolean" ? opts : Boolean(opts && opts.capture);
    const list = this._listeners.get(type) || [];
    if (!list.some((item) => item.fn === fn && item.capture === capture)) {
      list.push({ fn, capture, once: Boolean(opts && opts.once) });
      this._listeners.set(type, list);
    }
  }

  removeEventListener(type, fn, opts) {
    const capture = typeof opts === "boolean" ? opts : Boolean(opts && opts.capture);
    const list = this._listeners.get(type);
    if (!list) return;
    this._listeners.set(
      type,
      list.filter((item) => !(item.fn === fn && (opts === undefined || item.capture === capture)))
    );
  }

  listenerCount(type) {
    const list = this._listeners.get(type) || [];
    return list.length + (type === "click" && this._onclick ? 1 : 0);
  }

  dispatchEvent(event) {
    setEventProp(event, "target", this);
    const pathNodes = [];
    let cur = this;
    while (cur) {
      pathNodes.push(cur);
      cur = cur.parentNode;
    }
    const targets = event.bubbles ? pathNodes : [this];
    for (const node of targets) {
      if (event.propagationStopped) break;
      setEventProp(event, "currentTarget", node);
      const list = [...(node._listeners.get(event.type) || [])];
      for (const entry of list) {
        if (entry.once) node.removeEventListener(event.type, entry.fn, entry.capture);
        entry.fn.call(node, event);
      }
      if (event.type === "click" && node._onclick) {
        node._onclick.call(node, event);
      }
    }
    return !event.defaultPrevented;
  }

  click() {
    if (this.disabled) return;
    const type = (this.getAttribute("type") || "").toLowerCase();
    let changed = false;
    if (this.tagName === "INPUT" && type === "checkbox") {
      this.checked = !this.checked;
      changed = true;
    } else if (this.tagName === "INPUT" && type === "radio") {
      this.checked = true;
      changed = true;
    }
    const clickEvt = new FakeEvent("click", { bubbles: true, cancelable: true });
    this.dispatchEvent(clickEvt);
    if (changed) {
      this.dispatchEvent(new FakeEvent("change", { bubbles: true }));
    }
    const isSubmitBtn =
      (this.tagName === "BUTTON" && (type === "" || type === "submit")) ||
      (this.tagName === "INPUT" && type === "submit");
    if (isSubmitBtn && !clickEvt.defaultPrevented) {
      let form = this.parentNode;
      while (form && form.tagName !== "FORM") form = form.parentNode;
      if (form) form.dispatchEvent(new FakeEvent("submit", { bubbles: true, cancelable: true }));
    }
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }

  querySelectorAll(selector) {
    const groups = splitSelectorList(selector);
    const found = [];
    const seen = new Set();
    const walk = (node) => {
      for (const child of node.children) {
        for (const chain of groups) {
          if (matchesChain(child, chain, this)) {
            if (!seen.has(child)) {
              seen.add(child);
              found.push(child);
            }
            break;
          }
        }
        walk(child);
      }
    };
    walk(this);
    return found;
  }
}

function splitSelectorList(selector) {
  const parts = [];
  let cur = "";
  let quote = null;
  let bracket = 0;
  for (let i = 0; i < selector.length; i += 1) {
    const ch = selector[i];
    if (quote) {
      cur += ch;
      if (ch === quote && selector[i - 1] !== "\\") quote = null;
      continue;
    }
    if (ch === '"' || ch === "'") { quote = ch; cur += ch; continue; }
    if (ch === "[") bracket += 1;
    else if (ch === "]" && bracket > 0) bracket -= 1;
    if (ch === "," && bracket === 0) {
      if (cur.trim()) parts.push(parseChain(cur.trim()));
      cur = "";
      continue;
    }
    cur += ch;
  }
  if (cur.trim()) parts.push(parseChain(cur.trim()));
  return parts;
}

function parseChain(text) {
  const tokens = [];
  let cur = "";
  let quote = null;
  let bracket = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) {
      cur += ch;
      if (ch === quote && text[i - 1] !== "\\") quote = null;
      continue;
    }
    if (ch === '"' || ch === "'") { quote = ch; cur += ch; continue; }
    if (ch === "[") { bracket += 1; cur += ch; continue; }
    if (ch === "]" && bracket > 0) { bracket -= 1; cur += ch; continue; }
    if (bracket === 0 && (ch === ">" || /\s/.test(ch))) {
      if (cur) { tokens.push(cur); cur = ""; }
      if (ch === ">") {
        if (tokens[tokens.length - 1] !== ">") tokens.push(">");
      } else if (tokens.length && tokens[tokens.length - 1] !== " " && tokens[tokens.length - 1] !== ">") {
        tokens.push(" ");
      }
      continue;
    }
    cur += ch;
  }
  if (cur) tokens.push(cur);
  while (tokens[tokens.length - 1] === " " || tokens[tokens.length - 1] === ">") tokens.pop();
  return tokens;
}

function matchesChain(el, tokens, boundaryRoot) {
  if (!tokens.length || !matchesCompound(el, tokens[tokens.length - 1])) return false;
  let idx = tokens.length - 2;
  let cur = el;
  while (idx >= 0) {
    const comb = tokens[idx];
    const targetCompound = tokens[idx - 1];
    if (comb === ">") {
      cur = cur.parentNode;
      if (!cur || cur === boundaryRoot || cur.nodeType !== 1 || !matchesCompound(cur, targetCompound)) {
        return false;
      }
      idx -= 2;
    } else {
      let anc = cur.parentNode;
      let matched = null;
      while (anc && anc !== boundaryRoot && anc.nodeType === 1) {
        if (matchesCompound(anc, targetCompound)) {
          matched = anc;
          break;
        }
        anc = anc.parentNode;
      }
      if (!matched) return false;
      cur = matched;
      idx -= 2;
    }
  }
  return true;
}

function matchesCompound(el, compound) {
  let i = 0;
  while (i < compound.length) {
    const ch = compound[i];
    if (ch === "#") {
      const m = compound.slice(i + 1).match(/^[A-Za-z0-9_-]+/);
      if (!m || el.id !== m[0]) return false;
      i += 1 + m[0].length;
    } else if (ch === ".") {
      const m = compound.slice(i + 1).match(/^[A-Za-z0-9_-]+/);
      if (!m || !el.classList.contains(m[0])) return false;
      i += 1 + m[0].length;
    } else if (ch === "[") {
      const end = compound.indexOf("]", i + 1);
      if (end === -1) return false;
      const expr = compound.slice(i + 1, end).trim();
      const eq = expr.indexOf("=");
      if (eq === -1) {
        if (!el.hasAttribute(expr)) return false;
      } else {
        const attr = expr.slice(0, eq).trim();
        let val = expr.slice(eq + 1).trim();
        if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
          val = val.slice(1, -1);
        }
        if (el.getAttribute(attr) !== val) return false;
      }
      i = end + 1;
    } else {
      const m = compound.slice(i).match(/^[A-Za-z0-9_*-]+/);
      if (!m) return false;
      if (m[0] !== "*" && el.tagName !== m[0].toUpperCase()) return false;
      i += m[0].length;
    }
  }
  return true;
}

function parseAttributes(attrText, el) {
  let i = 0;
  const len = attrText.length;
  while (i < len) {
    while (i < len && /\s/.test(attrText[i])) i += 1;
    if (i >= len) break;
    const start = i;
    while (i < len && !/[\s=/>]/.test(attrText[i])) i += 1;
    const name = attrText.slice(start, i).toLowerCase();
    if (!name) { i += 1; continue; }
    while (i < len && /\s/.test(attrText[i])) i += 1;
    if (attrText[i] !== "=") {
      el.setAttribute(name, "");
      continue;
    }
    i += 1;
    while (i < len && /\s/.test(attrText[i])) i += 1;
    const q = attrText[i];
    let val = "";
    if (q === '"' || q === "'") {
      i += 1;
      const vStart = i;
      while (i < len && attrText[i] !== q) i += 1;
      val = decodeEntities(attrText.slice(vStart, i));
      if (attrText[i] === q) i += 1;
    } else {
      const vStart = i;
      while (i < len && !/\s/.test(attrText[i])) i += 1;
      val = decodeEntities(attrText.slice(vStart, i));
    }
    el.setAttribute(name, val);
  }
}

function parseFragment(html, ownerDocument) {
  const root = new FakeElement("div", ownerDocument);
  const stack = [root];
  let i = 0;
  while (i < html.length) {
    const lt = html.indexOf("<", i);
    if (lt === -1) {
      const text = decodeEntities(html.slice(i));
      if (text) stack[stack.length - 1].appendChild(new FakeText(text, ownerDocument));
      break;
    }
    if (lt > i) {
      const text = decodeEntities(html.slice(i, lt));
      if (text) stack[stack.length - 1].appendChild(new FakeText(text, ownerDocument));
    }
    if (html.startsWith("<!--", lt)) {
      const end = html.indexOf("-->", lt + 4);
      i = end === -1 ? html.length : end + 3;
      continue;
    }
    if (html.slice(lt, lt + 9).toUpperCase() === "<!DOCTYPE") {
      const gt = html.indexOf(">", lt);
      i = gt === -1 ? html.length : gt + 1;
      continue;
    }
    if (html[lt + 1] === "/") {
      const gt = html.indexOf(">", lt + 2);
      const closeTag = (gt === -1 ? html.slice(lt + 2) : html.slice(lt + 2, gt)).trim().toUpperCase();
      for (let k = stack.length - 1; k >= 1; k -= 1) {
        if (stack[k].tagName === closeTag) {
          const popped = stack[k];
          stack.length = k;
          if (popped.tagName === "TEXTAREA") popped._value = popped.textContent;
          if (popped.tagName === "SELECT") {
            const opts = popped.querySelectorAll("option");
            const sel = opts.find((o) => o.hasAttribute("selected")) || opts[0];
            popped._value = sel ? sel._optionValue() : "";
          }
          break;
        }
      }
      i = gt === -1 ? html.length : gt + 1;
      continue;
    }
    let j = lt + 1;
    let q = null;
    while (j < html.length) {
      const c = html[j];
      if (q) {
        if (c === q) q = null;
      } else {
        if (c === '"' || c === "'") q = c;
        else if (c === ">") break;
      }
      j += 1;
    }
    const rawTag = html.slice(lt + 1, j);
    const selfClosing = rawTag.endsWith("/");
    const cleanTag = selfClosing ? rawTag.slice(0, -1).trim() : rawTag.trim();
    const spaceIdx = cleanTag.search(/\s/);
    const tagName = (spaceIdx === -1 ? cleanTag : cleanTag.slice(0, spaceIdx)).toLowerCase();
    const attrText = spaceIdx === -1 ? "" : cleanTag.slice(spaceIdx + 1);
    const el = new FakeElement(tagName || "div", ownerDocument);
    if (attrText) parseAttributes(attrText, el);
    stack[stack.length - 1].appendChild(el);
    if (!selfClosing && !VOID_TAGS.has(tagName)) {
      stack.push(el);
    }
    i = j + 1;
  }
  return root.childNodes.map((n) => {
    n.parentNode = null;
    return n;
  });
}

class FakeDocument {
  constructor(htmlText) {
    this.nodeType = 9;
    this.readyState = "loading";
    this.documentElement = new FakeElement("html", this);
    this.body = new FakeElement("body", this);
    this.documentElement.appendChild(this.body);
    this.activeElement = this.body;
    this._listeners = new Map();

    const bodyMatch = htmlText.match(/<body[^>]*>([\s\S]*?)<\/body>/i);
    this.body.innerHTML = bodyMatch ? bodyMatch[1] : htmlText;
  }

  getElementById(id) {
    const target = String(id);
    const walk = (node) => {
      for (const child of node.children) {
        if (child.id === target) return child;
        const deeper = walk(child);
        if (deeper) return deeper;
      }
      return null;
    };
    return walk(this.documentElement);
  }

  querySelector(sel) {
    return this.documentElement.querySelector(sel);
  }

  querySelectorAll(sel) {
    return this.documentElement.querySelectorAll(sel);
  }

  createElement(tag) {
    return new FakeElement(tag, this);
  }

  contains(node) {
    return this.documentElement.contains(node);
  }

  addEventListener(type, fn, opts) {
    if (typeof fn !== "function") return;
    const list = this._listeners.get(type) || [];
    list.push({ fn, once: Boolean(opts && opts.once) });
    this._listeners.set(type, list);
  }

  removeEventListener(type, fn) {
    const list = this._listeners.get(type);
    if (!list) return;
    this._listeners.set(type, list.filter((item) => item.fn !== fn));
  }

  dispatchEvent(event) {
    setEventProp(event, "target", this);
    setEventProp(event, "currentTarget", this);
    const list = [...(this._listeners.get(event.type) || [])];
    for (const entry of list) {
      if (entry.once) this.removeEventListener(event.type, entry.fn);
      entry.fn.call(this, event);
    }
    return !event.defaultPrevented;
  }
}

async function flush(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) {
    await new Promise((resolve) => origSetTimeout(resolve, 0));
  }
}

const origSetTimeout = globalThis.setTimeout;
const origClearTimeout = globalThis.clearTimeout;
const origSetInterval = globalThis.setInterval;
const origClearInterval = globalThis.clearInterval;

let runCounter = 0;

async function bootApp(customState = {}) {
  runCounter += 1;
  const html = fs.readFileSync(INDEX_HTML_PATH, "utf8");
  const document = new FakeDocument(html);
  const $ = (id) => document.getElementById(id);

  let nextIntervalId = 1;
  const intervals = new Map();
  const timeouts = new Set();

  const fakeSetInterval = (fn, ms) => {
    const id = nextIntervalId++;
    intervals.set(id, { fn, ms });
    return id;
  };
  const fakeClearInterval = (id) => {
    intervals.delete(id);
  };
  const fakeSetTimeout = (fn, ms) => {
    const handle = origSetTimeout(() => {
      timeouts.delete(handle);
      fn();
    }, Math.min(Number(ms) || 0, 10));
    timeouts.add(handle);
    return handle;
  };
  const fakeClearTimeout = (handle) => {
    timeouts.delete(handle);
    origClearTimeout(handle);
  };

  const today = todayISO();
  const defaultExamDate = shiftISO(today, 30);

  const store = {
    settings: {
      exam_type: "math1",
      exam_date: defaultExamDate,
      daily_target_minutes: 180,
      daily_review_limit: 15,
      theme: "light",
      seed_status: "active",
      ...(customState.settings || {}),
    },
    countdownDays: customState.countdownDays ?? 30,
    mistakes: customState.mistakes || [
      {
        id: 10,
        title: "变限积分极限求值",
        subject: "高等数学",
        chapter: "函数、极限与连续",
        question_type: "解答题",
        source: "2023真题",
        difficulty: 4,
        stem: "求极限 $\\lim_{x \\to 0} \\frac{e^{x^2}-1}{x^2}$",
        wrong_attempt: "忘减 1",
        solution: "等价无穷小替换为 1",
        key_takeaway: "牢记等价无穷小",
        error_tags: ["概念不清"],
        images: [],
        mastery_status: "unmastered",
        review_stage: 0,
        review_count: 1,
        consecutive_correct: 0,
        next_review_date: today,
        is_starred: true,
        review_preview: {
          again: { interval_days: 1 },
          hard: { interval_days: 1 },
          good: { interval_days: 1 },
          easy: { interval_days: 7 },
        },
      },
      {
        id: 20,
        title: "二阶微分方程特解",
        subject: "高等数学",
        chapter: "常微分方程",
        question_type: "解答题",
        source: "660题",
        difficulty: 4,
        stem: "求 $y'' - 3y' + 2y = 2e^x$",
        wrong_attempt: "漏乘 x",
        solution: "单根设 $Axe^x$",
        key_takeaway: "单根乘 x",
        error_tags: ["公式记错"],
        images: [],
        mastery_status: "reviewing",
        review_stage: 1,
        review_count: 1,
        consecutive_correct: 0,
        next_review_date: today,
        is_starred: false,
        review_preview: {
          again: { interval_days: 1 },
          hard: { interval_days: 1 },
          good: { interval_days: 2 },
          easy: { interval_days: 7 },
        },
      },
    ],
    reviewsByMistake: customState.reviewsByMistake || {
      10: [
        {
          id: 101,
          mistake_id: 10,
          result: "good",
          result_label: "独立做出",
          prev_status: "unmastered",
          new_status: "reviewing",
          prev_stage: 0,
          new_stage: 1,
          spent_minutes: 4,
          note: "初次复盘",
          reviewed_at: `${today} 20:00:00`,
        },
      ],
    },
    plans: customState.plans || [
      {
        id: 2,
        plan_date: today,
        title: "高数刷题 20 题",
        subject: "高等数学",
        category: "刷题",
        priority: 1,
        priority_label: "高",
        planned_minutes: 60,
        actual_minutes: 0,
        status: "todo",
        note: "",
      },
    ],
    logs: customState.logs || [],
    syllabus: customState.syllabus || [
      {
        id: 1,
        subject: "高等数学",
        chapter: "函数、极限与连续",
        exam_scopes: ["math1", "math2", "math3"],
        scope_labels: ["数学一", "数学二", "数学三"],
        round1_status: "done",
        round2_status: "in_progress",
        round3_status: "not_started",
        mastery_percent: 60,
        mistake_total: 1,
        unmastered_count: 1,
        note: "",
      },
    ],
  };

  const requests = [];

  const mockFetch = async (url, init = {}) => {
    const parsed = new URL(url, "http://127.0.0.1");
    const method = (init.method || "GET").toUpperCase();
    const body = init.body ? JSON.parse(init.body) : null;
    requests.push({ method, pathname: parsed.pathname, searchParams: parsed.searchParams, body });

    if (customState.onRequest) {
      customState.onRequest({ method, pathname: parsed.pathname, body, store });
    }

    const ok = (data, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      text: async () => JSON.stringify(data),
    });

    const p = parsed.pathname;
    if (p === "/api/meta") {
      return ok({
        settings: store.settings,
        version: "1.0.0",
        today,
        subjects: ["高等数学", "线性代数", "概率论与数理统计"],
        plan_subjects: ["高等数学", "线性代数", "概率论与数理统计", "综合"],
        chapters_by_subject: {
          高等数学: ["函数、极限与连续", "常微分方程"],
          线性代数: ["特征值、特征向量与相似对角化"],
          概率论与数理统计: ["随机变量的数字特征"],
        },
        error_tags: ["概念不清", "计算失误", "公式记错"],
        question_types: ["选择题", "填空题", "解答题", "证明题"],
        activity_types: ["听课", "刷题", "错题复盘", "真题套卷", "背公式/笔记", "其他"],
        plan_categories: ["听课", "刷题", "错题复盘", "真题套卷", "背公式/笔记", "其他"],
        exam_type_labels: { math1: "数学一", math2: "数学二", math3: "数学三" },
        plan_templates: [{ id: "standard", name: "基础强化标准日" }],
        round_labels: { round1_status: "基础轮", round2_status: "强化轮", round3_status: "真题冲刺轮" },
        has_demo_data: true,
      });
    }
    if (p === "/api/settings" && method === "PATCH") {
      Object.assign(store.settings, body || {});
      return ok({ settings: store.settings });
    }
    if (p === "/api/dashboard") {
      return ok({
        today,
        exam_date: store.settings.exam_date,
        exam_type: store.settings.exam_type,
        countdown_days: store.countdownDays,
        today_study_minutes: 90,
        daily_target_minutes: store.settings.daily_target_minutes,
        target_percent: 50,
        today_problem_count: 10,
        today_review_count: 0,
        today_plan_total: store.plans.length,
        today_plan_done: store.plans.filter((x) => x.status === "done").length,
        today_plan_percent: 0,
        today_planned_minutes: 60,
        today_actual_minutes: 0,
        streak_days: 3,
        mistakes_summary: {
          total: store.mistakes.length,
          unmastered: 1,
          reviewing: 1,
          mastered: 0,
          due: store.mistakes.length,
          due_today: store.mistakes.length,
          overdue: 0,
          starred: 1,
        },
        daily_trend: [],
        subject_breakdown: [],
        weak_chapters: [],
        error_tag_stats: [],
        review_queue_preview: store.mistakes,
        review_queue_total: store.mistakes.length,
        today_plans: store.plans,
        yesterday_unfinished_count: 0,
        has_demo_data: true,
      });
    }
    if (p === "/api/mistakes" && method === "GET") {
      return ok({
        items: store.mistakes,
        total: store.mistakes.length,
        page: 1,
        page_size: 10,
        counts: {
          by_status: { unmastered: 1, reviewing: 1, mastered: 0 },
          overdue: 0,
        },
      });
    }
    const detailMatch = p.match(/^\/api\/mistakes\/(\d+)$/);
    if (detailMatch && method === "GET") {
      const id = Number(detailMatch[1]);
      const item = store.mistakes.find((m) => m.id === id) || store.mistakes[0];
      return ok({
        mistake: item,
        reviews: store.reviewsByMistake[id] || [],
        review_preview: item.review_preview,
      });
    }
    const reviewMatch = p.match(/^\/api\/mistakes\/(\d+)\/review$/);
    if (reviewMatch && method === "POST") {
      const id = Number(reviewMatch[1]);
      store.mistakes = store.mistakes.filter((m) => m.id !== id);
      return ok({
        mistake: { id, next_review_date: shiftISO(today, 7) },
        review: { result: body.result, result_label: "独立做出" },
        review_preview: {},
      });
    }
    if (p === "/api/reviews/queue") {
      return ok({
        items: [...store.mistakes],
        total_due: store.mistakes.length,
        overdue_count: 0,
        reviewed_today: 0,
      });
    }
    if (p === "/api/plans" && method === "GET") {
      return ok({
        date: today,
        items: store.plans,
        summary: {
          total: store.plans.length,
          todo: store.plans.filter((x) => x.status === "todo").length,
          done: store.plans.filter((x) => x.status === "done").length,
          deferred: 0,
          planned_minutes: 60,
          actual_minutes: 0,
        },
        yesterday_unfinished_count: 0,
      });
    }
    const planPatchMatch = p.match(/^\/api\/plans\/(\d+)$/);
    if (planPatchMatch && method === "PATCH") {
      const pid = Number(planPatchMatch[1]);
      const target = store.plans.find((x) => x.id === pid) || store.plans[0];
      Object.assign(target, body || {});
      return ok({ plan: target });
    }
    if (p === "/api/study-logs" && method === "GET") {
      return ok({
        items: store.logs,
        total_minutes: store.logs.reduce((s, x) => s + (x.duration_minutes || 0), 0),
        total_problems: 0,
        count: store.logs.length,
      });
    }
    if (p === "/api/study-logs" && method === "POST") {
      const newLog = { id: 100 + store.logs.length, created_at: `${today} 12:00:00`, ...body };
      store.logs.unshift(newLog);
      return ok({ study_log: newLog }, 201);
    }
    const logPutMatch = p.match(/^\/api\/study-logs\/(\d+)$/);
    if (logPutMatch && method === "PUT") {
      const lid = Number(logPutMatch[1]);
      const target = store.logs.find((x) => x.id === lid) || { id: lid };
      Object.assign(target, body || {});
      return ok({ study_log: target });
    }
    if (p === "/api/syllabus") {
      return ok({
        exam_type: store.settings.exam_type,
        items: store.syllabus,
        summary: {
          avg_mastery: 60,
          by_subject: [],
          rounds: {
            round1_status: { label: "基础轮", done: 1, in_progress: 0, total: 1, percent: 100 },
            round2_status: { label: "强化轮", done: 0, in_progress: 1, total: 1, percent: 0 },
            round3_status: { label: "真题冲刺轮", done: 0, in_progress: 0, total: 1, percent: 0 },
          },
        },
      });
    }
    return ok({});
  };

  globalThis.document = document;
  globalThis.window = { scrollTo: () => {} };
  globalThis.fetch = mockFetch;
  globalThis.setInterval = fakeSetInterval;
  globalThis.clearInterval = fakeClearInterval;
  globalThis.setTimeout = fakeSetTimeout;
  globalThis.clearTimeout = fakeClearTimeout;

  await import(`${APP_JS_URL}?run=${runCounter}`);
  document.dispatchEvent(new FakeEvent("DOMContentLoaded"));
  await flush(12);

  return {
    document,
    $,
    requests,
    store,
    activeIntervalCount: () => intervals.size,
    tickIntervals: (times = 1) => {
      for (let t = 0; t < times; t += 1) {
        for (const entry of Array.from(intervals.values())) {
          entry.fn();
        }
      }
    },
    teardown: () => {
      for (const id of Array.from(intervals.keys())) intervals.delete(id);
      for (const h of Array.from(timeouts)) origClearTimeout(h);
      timeouts.clear();
      globalThis.setInterval = origSetInterval;
      globalThis.clearInterval = origClearInterval;
      globalThis.setTimeout = origSetTimeout;
      globalThis.clearTimeout = origClearTimeout;
    },
  };
}

test("R1: 计时器运行中切换模式重置按钮状态且可立即再次启动", async () => {
  const ctx = await bootApp();
  try {
    const { document, $, tickIntervals } = ctx;
    document.querySelector('.nav-item[data-view="daily"]').click();
    await flush();

    $("timer-start").click();
    assert.equal($("timer-start").disabled, true);
    assert.equal($("timer-pause").disabled, false);

    document.querySelector('#timer-mode-seg .seg-btn[data-mode="exam"]').click();
    assert.equal($("timer-start").disabled, false, "切换模式后开始按钮应恢复可用");
    assert.equal($("timer-pause").disabled, true);
    assert.equal($("timer-finish").disabled, true);
    assert.equal($("timer-display").classList.contains("is-running"), false);
    assert.equal($("timer-display").textContent, "45:00");

    $("timer-start").click();
    assert.equal($("timer-start").disabled, true, "切换模式后应可立即再次点击开始");
    tickIntervals(2);
    assert.equal($("timer-display").textContent, "44:58");
  } finally {
    ctx.teardown();
  }
});

test("R2: 编辑每日计划修改日期在 PATCH /api/plans/:id 请求体中提交 plan_date", async () => {
  const ctx = await bootApp();
  try {
    const { document, $, requests } = ctx;
    const targetDate = shiftISO(todayISO(), 10);
    document.querySelector('.nav-item[data-view="daily"]').click();
    await flush();

    document.querySelector("[data-edit-plan]").click();
    assert.ok($("pe-date"), "应弹出计划编辑框含 #pe-date");
    $("pe-date").value = targetDate;
    $("pe-save").click();
    await flush();

    const patchReq = requests.find((r) => r.method === "PATCH" && r.pathname.startsWith("/api/plans/"));
    assert.ok(patchReq, "应发起 PATCH /api/plans/:id 请求");
    assert.equal(patchReq.body.plan_date, targetDate, "请求体必须包含修改后的 plan_date");
  } finally {
    ctx.teardown();
  }
});

test("R3: 总览点队列第 2 题复习并打分后不误判完成，且离开复习页暂停秒表", async () => {
  const ctx = await bootApp();
  try {
    const { document, $, tickIntervals } = ctx;
    const secondItem = document.querySelector('#overview-review-list li[data-mistake-id="20"]');
    assert.ok(secondItem, "总览待复习列表应存在第 2 题 (id=20)");
    secondItem.click();
    await flush(12);

    assert.ok(
      $("review-card-host").textContent.includes("二阶微分方程特解"),
      `应展示所点击的第 2 题，实际：${$("review-card-host").textContent}`
    );

    const goodBtn = document.querySelector('#review-scores [data-score="good"]');
    assert.ok(goodBtn);
    goodBtn.click();
    await flush(12);

    assert.equal($("review-empty").hidden, true, "还有剩余待复习题时不应提前显示本轮完成");
    assert.ok(
      $("review-card-host").textContent.includes("变限积分极限求值"),
      "打分后应继续显示队列剩余的第 1 题"
    );

    tickIntervals(3);
    const clockBeforeLeave = $("review-clock").textContent;
    assert.equal(clockBeforeLeave, "00:03");

    document.querySelector('.nav-item[data-view="overview"]').click();
    await flush();
    tickIntervals(5);
    assert.equal(
      $("review-clock").textContent,
      clockBeforeLeave,
      "离开专注复习页后秒表应暂停，不应后台自增"
    );
  } finally {
    ctx.teardown();
  }
});

test("R4-a: 保存关联计划的学习记录后 resetLogForm 清空 #log-plan", async () => {
  const ctx = await bootApp();
  try {
    const { document, $ } = ctx;
    document.querySelector('.nav-item[data-view="daily"]').click();
    await flush();

    $("log-plan").value = "2";
    $("log-duration").value = "30";
    $("log-submit").click();
    await flush();

    assert.equal($("log-plan").value, "", "保存后 #log-plan 应重置为不关联");
  } finally {
    ctx.teardown();
  }
});

test("R4-b: 编辑学习记录解除关联计划时 PUT /api/study-logs/:id 显式发送 plan_id: null", async () => {
  const day = todayISO();
  const ctx = await bootApp({
    logs: [
      {
        id: 7,
        study_date: day,
        subject: "高等数学",
        chapter: "",
        activity_type: "刷题",
        duration_minutes: 25,
        problem_count: 5,
        efficiency: 4,
        summary: "测试解绑",
        plan_id: 2,
        created_at: `${day} 10:00:00`,
      },
    ],
  });
  try {
    const { document, $, requests } = ctx;
    document.querySelector('.nav-item[data-view="daily"]').click();
    await flush();

    document.querySelector('[data-edit-log="7"]').click();
    assert.equal($("log-plan").value, "2");
    $("log-plan").value = "";
    $("log-submit").click();
    await flush();

    const putReq = requests.find((r) => r.method === "PUT" && r.pathname === "/api/study-logs/7");
    assert.ok(putReq, "应发起 PUT /api/study-logs/7");
    assert.ok(
      Object.prototype.hasOwnProperty.call(putReq.body, "plan_id"),
      "请求体必须显式包含 plan_id 字段"
    );
    assert.equal(putReq.body.plan_id, null, "选回不关联时 plan_id 必须为 null");
  } finally {
    ctx.teardown();
  }
});

test("R6: 重复开关模态框与确认弹层不叠加遮罩点击监听器且内点后遮罩仍可关闭", async () => {
  const ctx = await bootApp();
  try {
    const { document, $ } = ctx;
    for (let i = 0; i < 4; i += 1) {
      $("quick-add-mistake").click();
      assert.equal($("modal-root").hidden, false);
      document.querySelector("#modal-root .modal").click();
      assert.equal($("modal-root").hidden, false);
      $("modal-root").click();
      assert.equal($("modal-root").hidden, true);
      assert.ok(
        $("modal-root").listenerCount("click") <= 1,
        `modal-root click 监听数泄漏：${$("modal-root").listenerCount("click")}`
      );
    }

    for (let i = 0; i < 4; i += 1) {
      $("demo-clear-btn").click();
      assert.equal($("confirm-root").hidden, false);
      document.querySelector("#confirm-root .confirm-box").click();
      assert.equal($("confirm-root").hidden, false);
      $("confirm-root").click();
      await flush(4);
      assert.equal($("confirm-root").hidden, true);
      assert.ok(
        $("confirm-root").listenerCount("click") <= 1,
        `confirm-root click 监听数泄漏：${$("confirm-root").listenerCount("click")}`
      );
    }
  } finally {
    ctx.teardown();
  }
});

test("R7-1: 块级公式 $$x + 内插入快捷符号不误包额外 $，公式外仍自动包 $", async () => {
  const ctx = await bootApp();
  try {
    const { document, $ } = ctx;
    $("quick-add-mistake").click();
    const stem = $("ed-stem");
    const fracBtn = document.querySelector('#ed-toolbar .math-tool[data-snippet="0"]');

    stem.focus();
    stem.value = "$$x + ";
    stem.setSelectionRange(stem.value.length, stem.value.length);
    fracBtn.click();
    assert.equal(stem.value, "$$x + \\frac{}{}", "块级公式内不应额外包裹 $");

    stem.value = "求极限 ";
    stem.setSelectionRange(stem.value.length, stem.value.length);
    fracBtn.click();
    assert.equal(stem.value, "求极限 $\\frac{}{}$", "普通文本中应自动包裹 $...$");

    stem.value = "$$a$$ 再算 ";
    stem.setSelectionRange(stem.value.length, stem.value.length);
    fracBtn.click();
    assert.equal(stem.value, "$$a$$ 再算 $\\frac{}{}$", "闭合块级公式后回到普通文本应自动包裹 $");
  } finally {
    ctx.teardown();
  }
});

test("R7-2: 错题详情历史复习时间线显示中文状态而非英文枚举", async () => {
  const ctx = await bootApp();
  try {
    const { document, $ } = ctx;
    document.querySelector('.nav-item[data-view="mistakes"]').click();
    await flush();

    document.querySelector('[data-detail="10"]').click();
    await flush();

    const text = $("detail-timeline").textContent;
    assert.ok(text.includes("未掌握"), `时间线应含中文状态「未掌握」：${text}`);
    assert.ok(text.includes("巩固中"), `时间线应含中文状态「巩固中」：${text}`);
    assert.ok(!text.includes("unmastered"), `时间线不应暴露英文 unmastered：${text}`);
    assert.ok(!text.includes("reviewing"), `时间线不应暴露英文 reviewing：${text}`);
  } finally {
    ctx.teardown();
  }
});

test("R7-3: 保存新的考研目标日期后顶栏与侧栏倒计时立即更新", async () => {
  const updatedExamDate = shiftISO(todayISO(), 170);
  const ctx = await bootApp({
    countdownDays: 30,
    onRequest: ({ method, pathname, body, store }) => {
      if (method === "PATCH" && pathname === "/api/settings" && body && body.exam_date === updatedExamDate) {
        store.countdownDays = 170;
      }
    },
  });
  try {
    const { document, $ } = ctx;
    assert.ok($("countdown-badge").textContent.includes("30"));
    assert.equal($("sidebar-countdown-num").textContent, "30");

    document.querySelector('.nav-item[data-view="progress"]').click();
    await flush();

    $("set-exam-date").value = updatedExamDate;
    $("settings-save").click();
    await flush();

    assert.ok(
      $("countdown-badge").textContent.includes("170"),
      `保存考研日期后顶栏倒计时应更新为 170 天，实际：${$("countdown-badge").textContent}`
    );
    assert.equal(
      $("sidebar-countdown-num").textContent,
      "170",
      "保存考研日期后侧栏倒计时数字应立即更新为 170"
    );
  } finally {
    ctx.teardown();
  }
});

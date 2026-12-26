#!/usr/bin/env node
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const cp = require('node:child_process');

const REPO = path.resolve(__dirname, '..', '..');

/* ------------------------------------------------------------------ *
 * Lightweight zero-dependency real HTML parser & DOM tree engine     *
 * ------------------------------------------------------------------ */

const VOID_TAGS = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr']);
const RAW_TEXT_TAGS = new Set(['style', 'script']);

function decodeEntities(str) {
  return String(str)
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&apos;/g, "'")
    .replace(/&nbsp;/g, ' ')
    .replace(/&amp;/g, '&');
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

class TextNode {
  constructor(text) {
    this.nodeType = 3;
    this.nodeValue = String(text ?? '');
    this.parentNode = null;
  }
  get textContent() { return this.nodeValue; }
  set textContent(v) { this.nodeValue = String(v ?? ''); }
  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }
}

class ClassList {
  constructor(el) { this._el = el; }
  _parts() {
    return (this._el._attrs.get('class') || '').trim().split(/\s+/).filter(Boolean);
  }
  _save(arr) {
    if (arr.length) this._el._attrs.set('class', arr.join(' '));
    else this._el._attrs.delete('class');
  }
  contains(c) { return this._parts().includes(c); }
  add(...cs) {
    const cur = this._parts();
    for (const c of cs) if (c && !cur.includes(c)) cur.push(c);
    this._save(cur);
  }
  remove(...cs) {
    this._save(this._parts().filter(x => !cs.includes(x)));
  }
  toggle(c, force) {
    const has = this.contains(c);
    const want = force === undefined ? !has : !!force;
    if (want && !has) this.add(c);
    else if (!want && has) this.remove(c);
    return want;
  }
}

function parseSimpleSelector(part) {
  const res = { tag: null, id: null, classes: [], attrs: [] };
  let rest = part.trim();
  const tagMatch = rest.match(/^([a-zA-Z][a-zA-Z0-9_-]*)/);
  if (tagMatch) {
    res.tag = tagMatch[1].toUpperCase();
    rest = rest.slice(tagMatch[0].length);
  }
  while (rest.length > 0) {
    if (rest[0] === '#') {
      const m = rest.match(/^#([a-zA-Z0-9_-]+)/);
      if (!m) break;
      res.id = m[1];
      rest = rest.slice(m[0].length);
    } else if (rest[0] === '.') {
      const m = rest.match(/^\.([a-zA-Z0-9_-]+)/);
      if (!m) break;
      res.classes.push(m[1]);
      rest = rest.slice(m[0].length);
    } else if (rest[0] === '[') {
      const m = rest.match(/^\[([a-zA-Z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/);
      if (!m) break;
      const val = m[2] !== undefined ? m[2] : (m[3] !== undefined ? m[3] : m[4]);
      res.attrs.push({ name: m[1].toLowerCase(), value: val });
      rest = rest.slice(m[0].length);
    } else {
      break;
    }
  }
  return res;
}

function matchesSimple(el, spec) {
  if (!el || el.nodeType !== 1) return false;
  if (spec.tag && el.tagName !== spec.tag) return false;
  if (spec.id && el.id !== spec.id) return false;
  for (const c of spec.classes) {
    if (!el.classList.contains(c)) return false;
  }
  for (const a of spec.attrs) {
    if (!el.hasAttribute(a.name)) return false;
    if (a.value !== undefined && String(el.getAttribute(a.name)) !== a.value) return false;
  }
  return true;
}

function matchesSelector(el, selector) {
  const groups = selector.split(',').map(s => s.trim()).filter(Boolean);
  for (const group of groups) {
    const tokens = group.split(/\s+/).filter(Boolean).map(parseSimpleSelector);
    if (!tokens.length) continue;
    if (!matchesSimple(el, tokens[tokens.length - 1])) continue;
    let cur = el.parentNode;
    let idx = tokens.length - 2;
    while (idx >= 0 && cur && cur.nodeType === 1) {
      if (matchesSimple(cur, tokens[idx])) idx--;
      cur = cur.parentNode;
    }
    if (idx < 0) return true;
  }
  return false;
}

function parseHtmlInto(parent, html, doc) {
  const s = String(html ?? '');
  let pos = 0;
  const stack = [parent];
  const top = () => stack[stack.length - 1];

  while (pos < s.length) {
    const lt = s.indexOf('<', pos);
    if (lt < 0) {
      const txt = s.slice(pos);
      if (txt) top().appendChild(doc.createTextNode(decodeEntities(txt)));
      break;
    }
    if (lt > pos) {
      top().appendChild(doc.createTextNode(decodeEntities(s.slice(pos, lt))));
    }
    if (s.startsWith('<!--', lt)) {
      const end = s.indexOf('-->', lt + 4);
      pos = end < 0 ? s.length : end + 3;
      continue;
    }
    const gt = s.indexOf('>', lt + 1);
    if (gt < 0) break;
    const rawTag = s.slice(lt + 1, gt).trim();
    pos = gt + 1;

    if (!rawTag) continue;
    if (rawTag[0] === '/') {
      const closeName = rawTag.slice(1).trim().toUpperCase();
      for (let i = stack.length - 1; i >= 1; i--) {
        if (stack[i].tagName === closeName) {
          stack.length = i;
          break;
        }
      }
      continue;
    }

    const selfClose = rawTag.endsWith('/');
    const body = selfClose ? rawTag.slice(0, -1).trim() : rawTag;
    const mName = body.match(/^([a-zA-Z][a-zA-Z0-9_-]*)/);
    if (!mName) continue;
    const tagLower = mName[1].toLowerCase();
    const el = doc.createElement(tagLower);

    let attrStr = body.slice(mName[0].length);
    const attrRe = /([a-zA-Z_:][a-zA-Z0-9_.:-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
    let am;
    while ((am = attrRe.exec(attrStr)) !== null) {
      const k = am[1].toLowerCase();
      const v = am[2] !== undefined ? am[2] : (am[3] !== undefined ? am[3] : (am[4] !== undefined ? am[4] : ''));
      el.setAttribute(k, decodeEntities(v));
    }

    top().appendChild(el);

    if (RAW_TEXT_TAGS.has(tagLower) && !selfClose) {
      const closeRe = new RegExp('</' + tagLower + '\\s*>', 'i');
      const rest = s.slice(pos);
      const cm = closeRe.exec(rest);
      if (cm) {
        el.appendChild(doc.createTextNode(rest.slice(0, cm.index)));
        pos += cm.index + cm[0].length;
      } else {
        el.appendChild(doc.createTextNode(rest));
        pos = s.length;
      }
      continue;
    }

    if (!selfClose && !VOID_TAGS.has(tagLower)) {
      stack.push(el);
    }
  }
}

class Element {
  constructor(tag, doc) {
    this.nodeType = 1;
    this.tagName = String(tag).toUpperCase();
    this.ownerDocument = doc;
    this.parentNode = null;
    this.childNodes = [];
    this._attrs = new Map();
    this._listeners = new Map();
    this.style = { cssText: '' };
    this.classList = new ClassList(this);
    this._value = undefined;
    this._checked = false;
    this._disabled = false;
    this._hidden = false;
    this.colSpan = 1;
    this.onclick = null;
    this.onchange = null;
    this.oninput = null;
    this.onsubmit = null;
  }

  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  get firstChild() { return this.childNodes[0] || null; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
  get isConnected() {
    let cur = this;
    while (cur) {
      if (cur === this.ownerDocument.body || cur === this.ownerDocument.head || cur === this.ownerDocument.documentElement) return true;
      if (cur._forceConnected === true) return true;
      if (cur._forceConnected === false) return false;
      cur = cur.parentNode;
    }
    return false;
  }
  set isConnected(v) { this._forceConnected = !!v; }

  get id() { return this._attrs.get('id') || ''; }
  set id(v) { this.setAttribute('id', String(v)); }

  get className() { return this._attrs.get('class') || ''; }
  set className(v) { this.setAttribute('class', String(v)); }

  get type() { return this._attrs.get('type') || ''; }
  set type(v) { this.setAttribute('type', String(v)); }

  get placeholder() { return this._attrs.get('placeholder') || ''; }
  set placeholder(v) { this.setAttribute('placeholder', String(v)); }

  get title() { return this._attrs.get('title') || ''; }
  set title(v) { this.setAttribute('title', String(v)); }

  get src() { return this._attrs.get('src') || ''; }
  set src(v) { this.setAttribute('src', String(v)); }

  get alt() { return this._attrs.get('alt') || ''; }
  set alt(v) { this.setAttribute('alt', String(v)); }

  get href() { return this._attrs.get('href') || ''; }
  set href(v) { this.setAttribute('href', String(v)); }

  get htmlFor() { return this._attrs.get('for') || ''; }
  set htmlFor(v) { this.setAttribute('for', String(v)); }

  get hidden() { return this._hidden; }
  set hidden(v) {
    this._hidden = !!v;
    if (this._hidden) this._attrs.set('hidden', '');
    else this._attrs.delete('hidden');
  }

  get disabled() { return this._disabled; }
  set disabled(v) {
    this._disabled = !!v;
    if (this._disabled) this._attrs.set('disabled', '');
    else this._attrs.delete('disabled');
  }

  get checked() { return this._checked; }
  set checked(v) {
    this._checked = !!v;
    if (this._checked) this._attrs.set('checked', '');
    else this._attrs.delete('checked');
  }

  get options() {
    if (this.tagName !== 'SELECT') return undefined;
    return this.querySelectorAll('option');
  }

  get value() {
    if (this.tagName === 'SELECT') {
      const opts = this.options;
      if (this._value !== undefined) return this._value;
      return opts.length ? opts[0].value : '';
    }
    if (this._value !== undefined) return this._value;
    if (this._attrs.has('value')) return this._attrs.get('value');
    if (this.tagName === 'OPTION') return this.textContent;
    return '';
  }
  set value(v) {
    const sv = String(v ?? '');
    if (this.tagName === 'SELECT') {
      const opts = this.options;
      if (opts.some(o => o.value === sv)) this._value = sv;
      else this._value = opts.length ? opts[0].value : sv;
    } else {
      this._value = sv;
      this._attrs.set('value', sv);
    }
  }

  setAttribute(name, value) {
    const k = String(name).toLowerCase();
    const v = String(value ?? '');
    this._attrs.set(k, v);
    if (k === 'hidden') this._hidden = true;
    else if (k === 'disabled') this._disabled = true;
    else if (k === 'checked') this._checked = true;
    else if (k === 'value') this._value = v;
    else if (k === 'style') this.style.cssText = v;
  }
  getAttribute(name) {
    const k = String(name).toLowerCase();
    return this._attrs.has(k) ? this._attrs.get(k) : null;
  }
  hasAttribute(name) { return this._attrs.has(String(name).toLowerCase()); }
  removeAttribute(name) {
    const k = String(name).toLowerCase();
    this._attrs.delete(k);
    if (k === 'hidden') this._hidden = false;
    else if (k === 'disabled') this._disabled = false;
    else if (k === 'checked') this._checked = false;
  }

  appendChild(child) {
    if (!child) return child;
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.childNodes.push(child);
    return child;
  }
  removeChild(child) {
    const idx = this.childNodes.indexOf(child);
    if (idx >= 0) {
      this.childNodes.splice(idx, 1);
      child.parentNode = null;
    }
    return child;
  }
  append(...items) {
    for (const item of items) {
      if (typeof item === 'string') this.appendChild(this.ownerDocument.createTextNode(item));
      else if (item) this.appendChild(item);
    }
  }
  prepend(...items) {
    for (let i = items.length - 1; i >= 0; i--) {
      const item = typeof items[i] === 'string' ? this.ownerDocument.createTextNode(items[i]) : items[i];
      if (!item) continue;
      if (item.parentNode) item.parentNode.removeChild(item);
      item.parentNode = this;
      this.childNodes.unshift(item);
    }
  }
  replaceChildren(...items) {
    while (this.childNodes.length) this.removeChild(this.childNodes[0]);
    this.append(...items);
  }
  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }

  get textContent() {
    return this.childNodes.map(c => c.textContent).join('');
  }
  set textContent(v) {
    while (this.childNodes.length) this.removeChild(this.childNodes[0]);
    const s = String(v ?? '');
    if (s.length) this.appendChild(this.ownerDocument.createTextNode(s));
  }

  get innerHTML() {
    return this.childNodes.map(c => {
      if (c.nodeType === 3) return escapeHtml(c.nodeValue);
      const t = c.tagName.toLowerCase();
      let attrOut = '';
      for (const [k, v] of c._attrs.entries()) {
        attrOut += v === '' && (k === 'hidden' || k === 'disabled' || k === 'checked')
          ? ` ${k}`
          : ` ${k}="${String(v).replace(/"/g, '&quot;')}"`;
      }
      if (VOID_TAGS.has(t)) return `<${t}${attrOut}>`;
      return `<${t}${attrOut}>${c.innerHTML}</${t}>`;
    }).join('');
  }
  set innerHTML(html) {
    while (this.childNodes.length) this.removeChild(this.childNodes[0]);
    parseHtmlInto(this, html, this.ownerDocument);
  }

  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.childNodes) {
        if (ch.nodeType === 1) {
          if (matchesSelector(ch, sel)) out.push(ch);
          walk(ch);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }

  closest(sel) {
    let cur = this;
    while (cur && cur.nodeType === 1) {
      if (matchesSelector(cur, sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }

  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, new Set());
    this._listeners.get(type).add(fn);
  }
  removeEventListener(type, fn) {
    if (this._listeners.has(type)) this._listeners.get(type).delete(fn);
  }
  dispatchEvent(ev) {
    const event = typeof ev === 'string' ? { type: ev, target: this, preventDefault() {} } : Object.assign({ target: this, preventDefault() {} }, ev);
    const handler = this['on' + event.type];
    if (typeof handler === 'function') handler.call(this, event);
    const list = this._listeners.get(event.type);
    if (list) for (const fn of [...list]) fn.call(this, event);
    return true;
  }
  click() { return this.dispatchEvent({ type: 'click', target: this }); }
  reportValidity() { return true; }
  focus() {}
}

function createDocument() {
  const doc = {
    hidden: false,
    _listeners: new Map(),
    createElement(tag) { return new Element(tag, doc); },
    createTextNode(txt) { return new TextNode(txt); },
    getElementById(id) {
      const find = (node) => {
        for (const ch of node.childNodes) {
          if (ch.nodeType === 1) {
            if (ch.id === id) return ch;
            const hit = find(ch);
            if (hit) return hit;
          }
        }
        return null;
      };
      return find(doc.documentElement);
    },
    querySelector(sel) { return doc.documentElement.querySelector(sel); },
    querySelectorAll(sel) { return doc.documentElement.querySelectorAll(sel); },
    addEventListener(type, fn) {
      if (!doc._listeners.has(type)) doc._listeners.set(type, new Set());
      doc._listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      if (doc._listeners.has(type)) doc._listeners.get(type).delete(fn);
    },
  };
  doc.documentElement = new Element('html', doc);
  doc.head = new Element('head', doc);
  doc.body = new Element('body', doc);
  doc.documentElement.appendChild(doc.head);
  doc.documentElement.appendChild(doc.body);
  return doc;
}

function createFakeTimers() {
  let nextId = 1;
  const timeouts = new Map();
  const intervals = new Map();
  return {
    timeouts,
    intervals,
    setTimeout(fn, ms) {
      const id = nextId++;
      timeouts.set(id, { fn, ms });
      return id;
    },
    clearTimeout(id) { timeouts.delete(id); },
    setInterval(fn, ms) {
      const id = nextId++;
      intervals.set(id, { fn, ms });
      return id;
    },
    clearInterval(id) { intervals.delete(id); },
    runAllIntervalsOnce() {
      for (const [id, item] of [...intervals.entries()]) {
        if (intervals.has(id)) item.fn();
      }
    },
    runAllTimeouts() {
      for (const [id, item] of [...timeouts.entries()]) {
        timeouts.delete(id);
        item.fn();
      }
    },
  };
}

function loadLuciModule(filePath, depMap, globals) {
  const code = fs.readFileSync(filePath, 'utf8');
  const reqRe = /^\s*['"]require\s+([a-zA-Z0-9_.-]+)(?:\s+as\s+([a-zA-Z0-9_$]+))?['"]\s*;\s*$/gm;
  const paramNames = [];
  const paramValues = [];
  let m;
  while ((m = reqRe.exec(code)) !== null) {
    const modName = m[1];
    const alias = m[2] || modName.split('.').pop();
    if (!(modName in depMap)) {
      throw new Error(`Missing mock dependency '${modName}' for ${filePath}`);
    }
    paramNames.push(alias);
    paramValues.push(depMap[modName]);
  }
  for (const [k, v] of Object.entries(globals || {})) {
    if (!paramNames.includes(k)) {
      paramNames.push(k);
      paramValues.push(v);
    }
  }
  const fn = new Function(...paramNames, code);
  return fn(...paramValues);
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i++) {
    await Promise.resolve();
  }
}

/* ------------------------------------------------------------------ *
 * Suite 1: bixi_wifi.js (Fault 1 crash fix + Fault 4 signal clamp)   *
 * ------------------------------------------------------------------ */

async function testBixiWifi() {
  const doc = createDocument();
  const timers = createFakeTimers();
  const toasts = [];
  let rpcImpls = {};

  const rpc = {
    declare(spec) {
      return (...args) => {
        const key = `${spec.object}.${spec.method}`;
        if (!rpcImpls[key]) throw new Error(`Unexpected RPC ${key}`);
        return rpcImpls[key](...args);
      };
    },
  };
  const view = { extend: (o) => o };
  const L = {
    resolveDefault(p, def) {
      return Promise.resolve(p).catch(() => def);
    },
  };
  const M = {
    injectCss() {},
    localizeMenu() {},
    toast(msg, opts) { toasts.push({ msg, opts }); },
  };
  const win = { location: { href: '' } };

  const wifiView = loadLuciModule(
    path.join(REPO, 'bixi/overlay/www/luci-static/resources/view/mu300/bixi_wifi.js'),
    { view, rpc, 'mu300.common': M },
    {
      document: doc,
      window: win,
      L,
      confirm: () => true,
      setTimeout: timers.setTimeout,
      clearTimeout: timers.clearTimeout,
      setInterval: timers.setInterval,
      clearInterval: timers.clearInterval,
    },
  );

  // 1. load() + render() normal path with Fault 4 signal samples
  let idleMinutes = 15;
  let idleSetCalls = [];
  let kickCalls = [];
  let setCalls = [];
  let qrPayload = { ok: true, ssid: 'BixiAP', png_base64: 'AAAA' };

  rpcImpls = {
    'bixi-wifi.get': async () => ({
      ok: true, active: true, ssid: 'BixiAP', band: 'a', standard: '7', security: 'wpa3',
      hidden: false, country: 'US', channel: 36, freq: 5180, width: '160 MHz', txpower: 17,
      clients_count: 6, has_password: true,
    }),
    'bixi-wifi.clients': async () => ({
      ok: true, clients_count: 6,
      clients: [
        { mac: 'aa:bb:cc:dd:ee:01', hostname: 'zero-sig', ip: '10.42.0.10', signal: 0, ack_signal: 0 },
        { mac: 'aa:bb:cc:dd:ee:02', hostname: 'null-sig', ip: '10.42.0.11', signal: null, ack_signal: null },
        { mac: 'aa:bb:cc:dd:ee:03', hostname: 'undef-sig', ip: '10.42.0.12' },
        { mac: 'aa:bb:cc:dd:ee:04', hostname: 'pos-sig', ip: '10.42.0.13', signal: 5 },
        { mac: 'aa:bb:cc:dd:ee:05', hostname: 'low-sig', ip: '10.42.0.14', signal: -150 },
        { mac: 'aa:bb:cc:dd:ee:06', hostname: 'good-sig', ip: '10.42.0.15', signal: -62, ack_signal: -55 },
      ],
    }),
    'bixi-wifi.idle_get': async () => ({ ok: true, minutes: idleMinutes }),
    'bixi-wifi.idle_set': async (m) => {
      idleSetCalls.push(m);
      idleMinutes = m;
      return { ok: true, minutes: m };
    },
    'bixi-wifi.qr': async () => qrPayload,
    'bixi-wifi.kick': async (mac) => { kickCalls.push(mac); return { ok: true }; },
    'bixi-wifi.set': async (...args) => { setCalls.push(args); return { ok: true, config: { active: true, ssid: args[1], band: args[3], standard: args[4], security: args[5] } }; },
  };

  const loaded = await wifiView.load();
  assert.equal(loaded.length, 3);
  const root = wifiView.render(loaded);
  doc.body.appendChild(root);

  // Verify #bw-idle exists and has required options
  const idleSel = root.querySelector('#bw-idle');
  assert.ok(idleSel, '#bw-idle select must exist');
  assert.equal(idleSel.tagName, 'SELECT');
  const optValues = idleSel.options.map(o => o.value);
  for (const v of ['0', '5', '10', '15', '30', '60']) {
    assert.ok(optValues.includes(v), `#bw-idle missing option ${v}`);
  }
  assert.equal(idleSel.value, '15');

  // Verify Fault 4 client signal rendering
  const rows = root.querySelectorAll('#bw-clients-body tr');
  assert.equal(rows.length, 6);
  for (let i = 0; i < 5; i++) {
    const tds = rows[i].querySelectorAll('td');
    assert.equal(tds[3].textContent, '--', `row ${i} invalid signal must render as '--'`);
    assert.notEqual(tds[3].style.color, '#37c978', `row ${i} invalid signal must not be green`);
    assert.equal(tds[2].title, '', `row ${i} invalid ack_signal must not set title`);
  }
  const goodTds = rows[5].querySelectorAll('td');
  assert.match(goodTds[3].textContent, /-62 dBm · 很好/);
  assert.equal(goodTds[3].style.color, '#37c978');
  assert.equal(goodTds[2].title, 'ACK 信号: -55 dBm');

  // Test #bw-idle onchange: success -> rollback on ok:false -> reject
  idleSel.value = '30';
  idleSel.dispatchEvent('change');
  await flushMicrotasks();
  assert.deepEqual(idleSetCalls, [30]);
  assert.equal(idleSel.disabled, false);
  assert.deepEqual(toasts[toasts.length - 1].opts, { type: 'success' });

  rpcImpls['bixi-wifi.idle_set'] = async () => ({ ok: false, error: 'idle_invalid' });
  rpcImpls['bixi-wifi.idle_get'] = async () => ({ ok: true, minutes: 30 });
  idleSel.value = '60';
  idleSel.dispatchEvent('change');
  await flushMicrotasks();
  assert.equal(idleSel.value, '30');
  assert.equal(idleSel.disabled, false);
  assert.deepEqual(toasts[toasts.length - 1].opts, { type: 'error' });

  // Also test callIdleGet rejecting inside rollback without unhandledRejection
  rpcImpls['bixi-wifi.idle_get'] = async () => { throw new Error('rpc down'); };
  idleSel.value = '5';
  idleSel.dispatchEvent('change');
  await flushMicrotasks();
  assert.equal(idleSel.disabled, false);

  // Test callIdleSet rejecting directly
  rpcImpls['bixi-wifi.idle_set'] = async () => { throw new Error('net err'); };
  idleSel.value = '10';
  idleSel.dispatchEvent('change');
  await flushMicrotasks();
  assert.equal(idleSel.disabled, false);
  assert.deepEqual(toasts[toasts.length - 1].opts, { type: 'error' });

  // Test band=6ghz rules
  const bandSel = root.querySelector('#bw-band');
  const secSel = root.querySelector('#bw-sec');
  const stdSel = root.querySelector('#bw-std');
  stdSel.value = '5';
  secSel.value = 'open';
  bandSel.value = '6ghz';
  bandSel.dispatchEvent('change');
  assert.equal(secSel.value, 'wpa3');
  assert.equal(stdSel.value, '6');
  assert.equal(secSel.querySelector('option[value="open"]').disabled, true);
  assert.equal(stdSel.querySelector('option[value="5"]').disabled, true);

  // Test eye button toggle
  const passIn = root.querySelector('#bw-pass');
  const eyeBtn = root.querySelector('#bw-eye');
  assert.equal(passIn.type, 'password');
  eyeBtn.click();
  assert.equal(passIn.type, 'text');
  eyeBtn.click();
  assert.equal(passIn.type, 'password');

  // Test QR modal PNG & text fallback & close
  root.querySelector('#bw-qr').click();
  await flushMicrotasks();
  assert.equal(root.querySelector('#bw-qr-modal').hidden, false);
  assert.ok(root.querySelector('#bw-qr-body img'));
  root.querySelector('#bw-qr-close').click();
  assert.equal(root.querySelector('#bw-qr-modal').hidden, true);

  qrPayload = { ok: true, ssid: 'BixiAP', qr_text: 'WIFI:T:WPA;S:BixiAP;P:secret;;' };
  root.querySelector('#bw-qr').click();
  await flushMicrotasks();
  assert.match(root.querySelector('#bw-qr-body').textContent, /WIFI:T:WPA/);
  root.querySelector('#bw-qr-modal').dispatchEvent({ type: 'click', target: root.querySelector('#bw-qr-modal') });
  assert.equal(root.querySelector('#bw-qr-modal').hidden, true);

  // Test apply & kick toast objects
  root.querySelector('#bw-apply').click();
  await flushMicrotasks();
  assert.equal(setCalls.length, 1);
  goodTds[7].querySelector('button').click();
  await flushMicrotasks();
  assert.deepEqual(kickCalls, ['aa:bb:cc:dd:ee:06']);

  // Every single M.toast call must pass an options object { type: ... }
  assert.ok(toasts.length >= 4);
  for (const t of toasts) {
    assert.equal(typeof t.opts, 'object', `M.toast must receive options object, got ${typeof t.opts}`);
    assert.ok(t.opts.type === 'success' || t.opts.type === 'error');
  }

  // Test defensive render([null, null, null]) and paintIdle edge values (0, 90, "bad")
  const rootNull = wifiView.render([null, null, null]);
  const idleNull = rootNull.querySelector('#bw-idle');
  assert.equal(idleNull.value, '0');
  const opt0 = idleNull.options.find(o => o.value === '0');
  assert.ok(opt0 && opt0.textContent === '关闭（常开不休眠）');
  assert.ok(!idleNull.options.some(o => /^0\s*分钟/.test(o.textContent.trim())));

  const root90 = wifiView.render([{ ok: false, error: 'boom' }, {}, { minutes: 90 }]);
  assert.equal(root90.querySelector('#bw-idle').value, '90');

  const rootBad = wifiView.render([{}, {}, { minutes: 'bad' }]);
  assert.equal(rootBad.querySelector('#bw-idle').value, '0');
  assert.ok(!rootBad.querySelector('#bw-idle').options.some(o => o.value === 'NaN'));

  // Disconnecting root clears interval timer
  assert.ok(timers.intervals.size >= 1);
  root.remove();
  rootNull.isConnected = false;
  root90.isConnected = false;
  rootBad.isConnected = false;
  timers.runAllIntervalsOnce();
  assert.equal(timers.intervals.size, 0, 'bixi_wifi.js intervals must clear when disconnected');

  console.log('  [PASS] Suite 1: bixi_wifi.js (Fault 1 + Fault 4 + M.toast + timers)');
}

/* ------------------------------------------------------------------ *
 * Suite 2: device.js + overlay network-performance.js + flow-offload *
 * ------------------------------------------------------------------ */

async function testDeviceAccel() {
  const doc = createDocument();
  const timers = createFakeTimers();
  let rpcHandlers = {};
  const rpcCalls = [];

  const rpc = {
    declare(spec) {
      return (...args) => {
        const key = `${spec.object}.${spec.method}`;
        rpcCalls.push({ key, args });
        if (!rpcHandlers[key]) throw new Error(`Unexpected RPC ${key}`);
        return rpcHandlers[key](...args);
      };
    },
  };
  const baseclass = { extend: (o) => o };
  const view = { extend: (o) => o };
  const L = {
    hasViewPermission: () => true,
    resolveDefault: (p, d) => Promise.resolve(p).catch(() => d),
    url: (...parts) => '/' + parts.join('/'),
  };
  const M = {
    uiLanguage: () => 'zh',
    translate: (s) => s,
    localize: () => {},
    injectCss: () => {},
    localizeMenu: () => {},
    esc: (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
    toast: () => {},
    busy: () => ({ close() {} }),
    confirmBox: async () => true,
    callUsbGet: async () => ({ ok: true, supported: false }),
    callUsbSet: async () => ({ ok: true }),
    callUsbNetList: async () => ({ ok: true, items: [] }),
    callUsbNetAdd: async () => ({ ok: true }),
  };

  const globals = {
    document: doc,
    window: { location: { href: '' } },
    L,
    setTimeout: timers.setTimeout,
    clearTimeout: timers.clearTimeout,
    setInterval: timers.setInterval,
    clearInterval: timers.clearInterval,
  };

  const FlowOffload = loadLuciModule(
    path.join(REPO, 'bixi/overlay/www/luci-static/resources/mu300/flow-offload.js'),
    { baseclass, rpc, 'mu300.common': M },
    globals,
  );
  const NetworkPerformance = loadLuciModule(
    path.join(REPO, 'bixi/overlay/www/luci-static/resources/mu300/network-performance.js'),
    { baseclass, rpc, 'mu300.common': M, 'mu300.flow-offload': FlowOffload },
    globals,
  );

  // Also load upstream device.js mounting our real NetworkPerformance
  const noopMount = { mount: () => ({ dispose() {} }) };
  const deviceView = loadLuciModule(
    path.join(REPO, 'openwrt/luci-app-mu300/htdocs/luci-static/resources/view/mu300/device.js'),
    {
      view,
      rpc,
      'mu300.common': M,
      'mu300.network-performance': NetworkPerformance,
      'mu300.wifi-sleep': noopMount,
      'mu300.nfc': noopMount,
      'mu300.buttons': noopMount,
    },
    globals,
  );

  // Scenario A: default westwood + all accel off
  let netState = {
    ok: true, supported: true, available: ['westwood', 'cubic', 'bbr'],
    current: 'westwood', qdisc: 'fq_codel', selection: 'default',
    defaults: { algorithm: 'westwood', qdisc: 'fq_codel' },
  };
  let accelState = {
    ok: true, supported: true, enabled: false, master_enabled: false,
    flow_offload: false, flow_active: false, flow_table_present: false,
    flow_paused_for_mihomo: false, flow_devices: ['rmnet_data0', 'rmnet_data1', 'wlan0'],
    irq_rps: false, mihomo_bigcore: false, mihomo_active: false, meta_present: false,
    irq_masks: { ath12k: '0x10', ipa: '0x20', rps: '0x3f', xps_wlan: '0x10' },
  };

  rpcHandlers = {
    'unisoc-device-usb.get': async () => ({ ok: true, supported: false }),
    'unisoc-network-performance.get': async () => Object.assign({}, netState),
    'unisoc-network-performance.apply': async (alg) => {
      netState = Object.assign({}, netState, { current: alg, selection: alg, qdisc: alg === 'bbr' ? 'fq' : 'fq_codel' });
      return Object.assign({}, netState);
    },
    'unisoc-network-performance.get_accel': async () => Object.assign({}, accelState),
    'unisoc-network-performance.apply_accel': async (key, val) => {
      accelState = Object.assign({}, accelState, { [key]: val });
      if (key === 'irq_rps' && val) {
        accelState.irq_rps_status = {
          ath12k_irqs: 2, ath12k_applied: 2, ipa_irqs: 3, ipa_applied: 3,
          rps_devices: ['rmnet_data0', 'wlan0'], xps_queues: 4, errors: [],
        };
      }
      if (key === 'mihomo_bigcore' && val) {
        accelState.mihomo_active = true;
        accelState.mihomo_pids = 2;
        accelState.mihomo_affinity_applied = 2;
      }
      if (key === 'flow_offload') {
        accelState.enabled = val;
        accelState.flow_paused_for_mihomo = val && (accelState.mihomo_active || accelState.meta_present);
        accelState.flow_active = val && !accelState.flow_paused_for_mihomo;
      }
      return Object.assign({}, accelState);
    },
    'unisoc-network-performance.get_offload': async () => ({
      ok: true, supported: true, enabled: !!accelState.flow_offload,
      flow_offload: !!accelState.flow_offload, flow_active: !!accelState.flow_active,
      flow_paused_for_mihomo: false, flow_devices: ['rmnet_data0', 'wlan0'],
    }),
    'unisoc-network-performance.apply_offload': async (en) => ({
      ok: true, supported: true, enabled: en, flow_offload: en, flow_active: en,
      flow_paused_for_mihomo: false, flow_devices: ['rmnet_data0', 'wlan0'],
    }),
  };

  const loaded = await deviceView.load();
  const root = deviceView.render(loaded);
  doc.body.appendChild(root);
  await flushMicrotasks();

  const algSel = root.querySelector('#mud-network-algorithm');
  const bbrBtn = root.querySelector('#mud-network-bbr-btn');
  const irqBtn = root.querySelector('#mud-accel-irq-switch');
  const bigBtn = root.querySelector('#mud-accel-bigcore-switch');
  const flowBtn = root.querySelector('#mud-flow-offload-switch');
  const banner = root.querySelector('#mud-accel-mihomo-banner');
  const badge = root.querySelector('#mud-accel-status-badge');

  assert.ok(algSel && bbrBtn && irqBtn && bigBtn && flowBtn && banner && badge);
  assert.match(algSel.options[0].textContent, /WESTWOOD/);
  assert.equal(bbrBtn.hidden, false);
  assert.equal(bbrBtn.disabled, false);
  assert.equal(irqBtn.getAttribute('aria-checked'), 'false');
  assert.equal(bigBtn.getAttribute('aria-checked'), 'false');
  assert.equal(flowBtn.getAttribute('aria-checked'), 'false');
  assert.equal(banner.hidden, true);

  // Scenario B: one-click BBR
  bbrBtn.click();
  await flushMicrotasks();
  assert.ok(rpcCalls.some(c => c.key === 'unisoc-network-performance.apply' && c.args[0] === 'bbr'));
  assert.equal(bbrBtn.disabled, true);
  assert.match(bbrBtn.textContent, /BBR \+ FQ/);

  // Scenario C: toggle irq_rps and mihomo_bigcore
  irqBtn.click();
  await flushMicrotasks();
  assert.ok(rpcCalls.some(c => c.key === 'unisoc-network-performance.apply_accel' && c.args[0] === 'irq_rps' && c.args[1] === true));
  assert.equal(irqBtn.getAttribute('aria-checked'), 'true');
  assert.match(root.querySelector('#mud-accel-irq-detail').textContent, /ath12k 2\/2.*IPA 3\/3.*RPS 2.*XPS 4/);

  bigBtn.click();
  await flushMicrotasks();
  assert.ok(rpcCalls.some(c => c.key === 'unisoc-network-performance.apply_accel' && c.args[0] === 'mihomo_bigcore' && c.args[1] === true));
  assert.equal(bigBtn.getAttribute('aria-checked'), 'true');
  assert.match(root.querySelector('#mud-accel-bigcore-detail').textContent, /2\/2 PID/);
  // mihomo is now active and flow_offload is off -> soft banner visible
  assert.equal(banner.hidden, false);

  // Scenario D: enable flow_offload while mihomo is running -> paused banner
  flowBtn.click();
  await flushMicrotasks();
  assert.equal(flowBtn.getAttribute('aria-checked'), 'true');
  assert.equal(banner.hidden, false);
  assert.match(banner.textContent, /mihomo.*Meta/);
  assert.match(badge.textContent, /避让暂停/);

  // Scenario E: mihomo exits -> refresh -> flow_active
  accelState.mihomo_active = false;
  accelState.meta_present = false;
  accelState.flow_paused_for_mihomo = false;
  accelState.flow_active = true;
  const refreshBtns = root.querySelectorAll('.mud-flow-offload .mud-device-head button');
  refreshBtns[0].click();
  await flushMicrotasks();
  assert.equal(banner.hidden, true);
  assert.match(badge.textContent, /转发加速运行中/);
  assert.match(root.querySelector('#mud-accel-devices').textContent, /rmnet_data0.*wlan0/);

  // Turn irq_rps off -> reboot notice shown
  irqBtn.click();
  await flushMicrotasks();
  assert.equal(irqBtn.getAttribute('aria-checked'), 'false');
  assert.match(root.querySelector('.mud-flow-offload [role="status"]').textContent, /下次重启恢复/);

  deviceView.unload();

  // Scenario F: graceful fallback when get_accel rejects
  const fbHost = doc.createElement('div');
  doc.body.appendChild(fbHost);
  rpcHandlers['unisoc-network-performance.get_accel'] = async () => { throw new Error('method not found'); };
  const fbInst = FlowOffload.mount(fbHost);
  await flushMicrotasks();
  assert.equal(fbHost.querySelector('#mud-accel-irq-switch').closest('.mud-accel-item').hidden, true);
  assert.equal(fbHost.querySelector('#mud-flow-offload-switch').disabled, false);
  fbInst.dispose();

  console.log('  [PASS] Suite 2: device.js + network-performance.js + flow-offload.js (Fault 3)');
}

/* ------------------------------------------------------------------ *
 * Suite 3: overlay home.js (5G-A badge, NR-CA carriers, accel strip) *
 * ------------------------------------------------------------------ */

async function testHome5GA() {
  const doc = createDocument();
  const timers = createFakeTimers();
  let accelResp = {
    ok: true, supported: true, irq_rps: true, mihomo_bigcore: true,
    flow_offload: true, flow_active: false, flow_paused_for_mihomo: true,
  };
  let netperfResp = { ok: true, supported: true, current: 'bbr', qdisc: 'fq' };

  const rpc = {
    declare(spec) {
      return async () => {
        if (spec.method === 'get_accel') {
          if (accelResp instanceof Error) throw accelResp;
          return accelResp;
        }
        if (spec.method === 'get') {
          if (netperfResp instanceof Error) throw netperfResp;
          return netperfResp;
        }
        return { ok: true };
      };
    },
  };
  const view = { extend: (o) => o };
  const uci = { load: async () => {}, get: () => '2' };
  const L = {
    resolveDefault: (p, d) => Promise.resolve(p).catch(() => d),
    url: (...parts) => '/cgi-bin/luci/' + parts.join('/'),
  };
  const M = {
    injectCss: () => {},
    watchSms: () => {},
    localize: () => {},
    simSelector: () => {},
    selectedSlot: () => 0,
    uiLanguage: () => 'zh',
    translate: (s) => s,
    v: (id) => doc.getElementById('mud-' + id),
    set: (id, val) => { const e = doc.getElementById('mud-' + id); if (e) e.textContent = val == null || val === '' ? '--' : String(val); },
    esc: (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
    qLabel: () => '极佳',
    qScore: () => 9.5,
    qCol: () => '#2FBF71',
    carrierName: (op) => (op && op.name) || '--',
    PLMN_CN: {},
    fmtUptime: (s) => `${s}s`,
    fmtBytes: (b) => `${b}B`,
    fmtRate: (r) => `${r}B/s`,
    fmtTrafficBytes: (b) => `${b}B`,
    spark: () => {},
    mergeCell: (prev, cell) => cell || prev,
    callStatus: async () => ({}),
    callSimGet: async () => ({}),
    callRates: async () => ({ available: false }),
    callLockGet: async () => ({}),
    callLockSet: async () => ({}),
    waitLockJob: async () => ({}),
    callAct: async () => ({}),
    callBootAct: async () => ({}),
    neighborRows: () => [],
    fmtBatterySummary: () => '--',
    slotName: (s) => 'SIM' + (Number(s) + 1),
    busy: () => ({ close() {} }),
    confirmBox: async () => true,
    toast: () => {},
  };
  const R = {
    seconds: () => 2,
    poll: () => () => {},
    rateDelta: () => null,
  };
  const Boot = { mount: () => {} };
  const SimRadio = { mount: () => {} };
  const SimPin = { notice: () => ({ observe() {}, dispose() {} }) };

  const homeView = loadLuciModule(
    path.join(REPO, 'bixi/overlay/www/luci-static/resources/view/mu300/home.js'),
    {
      view, uci, rpc,
      'mu300.refresh': R,
      'mu300.common': M,
      'mu300.boot-controls': Boot,
      'mu300.sim-radio': SimRadio,
      'mu300.sim-pin': SimPin,
    },
    {
      document: doc,
      window: { location: { href: '' } },
      L,
      setTimeout: timers.setTimeout,
      clearTimeout: timers.clearTimeout,
      setInterval: timers.setInterval,
      clearInterval: timers.clearInterval,
    },
  );

  // Minimal stub for wire() if it touches optional calls
  homeView.wire = () => {};

  const root = homeView.render();
  doc.body.appendChild(root);
  timers.runAllTimeouts();
  await flushMicrotasks();

  // Verify accel strip visible
  const strip = doc.getElementById('mud-accel-strip');
  assert.ok(strip);
  assert.equal(strip.hidden, false);
  assert.match(strip.innerHTML, /TCP: BBR/);
  assert.match(strip.innerHTML, /IRQ\/RPS: 开/);
  assert.match(strip.innerHTML, /mihomo大核: 开/);
  assert.match(strip.innerHTML, /卸载: 避让暂停/);
  assert.match(strip.innerHTML, /\/cgi-bin\/luci\/admin\/modem\/device/);

  // Scenario A: 5G-A SA 2CC + XSS probe
  const baseInfo = { host: 'bixi-owrt', uptime: 120, modem: { alive: 1, sims: [{ slot: 0, state: 'ready' }] }, wan: {} };
  homeView.update({
    info: baseInfo,
    cell: {
      ts: 100, card: 0, partial: 0, cfun: 1,
      reg: { stat: 1, act: 11 }, reg5g: { stat: 1, act: 11 },
      operator: { name: '中国移动', plmn: '46000', act: 11 },
      sig_src: 'nr', sig: { rsrp: -82, rsrq: -8, sinr: 22 },
      nr: { band: 78, bw_mhz: 100, pci: 123, arfcn: 633984 },
      lte: null,
      nr5g: {
        is_5ga: true, nr_ca: true, ca_count: 2, air_max_dl_mbps: 1200,
        carriers: [
          { role: 'PCC<img src=x onerror=1>', band: 78, band_name: 'n78', bw_mhz: 100, pci: 123, arfcn: 633984 },
          { role: 'SCC1', band: 28, band_name: 'n28', bw_mhz: 40, pci: 124, arfcn: 151600 },
        ],
      },
    },
  });
  assert.equal(doc.getElementById('mud-rat').firstChild.nodeValue, '5G-A SA');
  assert.equal(doc.getElementById('mud-5ga-badge').hidden, false);
  assert.equal(doc.getElementById('mud-5ga-badge').textContent, '5G-A · 2CC');
  const cellHtml = doc.getElementById('mud-cellline').innerHTML;
  assert.match(cellHtml, /n78.*100 MHz/);
  assert.match(cellHtml, /n28.*40 MHz/);
  assert.ok(!cellHtml.includes('<img'), 'XSS tag must be escaped in cellline');
  assert.match(doc.getElementById('mud-metric-chips').innerHTML, /峰值 1200 Mbps/);

  // Fast-tier merge without nr5g preserves previous 5G-A state
  homeView.update({
    info: baseInfo,
    sig: {
      ts: 102, card: 0, cfun: 1,
      reg: { stat: 1, act: 11 }, reg5g: { stat: 1, act: 11 },
      sig_src: 'nr', sig: { rsrp: -80, rsrq: -7, sinr: 23 },
      nr: { band: 78, bw_mhz: 100, pci: 123, arfcn: 633984 },
      lte: null,
    },
  });
  assert.equal(doc.getElementById('mud-rat').firstChild.nodeValue, '5G-A SA');
  assert.equal(doc.getElementById('mud-5ga-badge').hidden, false);

  // Scenario B: 5G-A NSA
  homeView.update({
    info: baseInfo,
    cell: {
      ts: 105, card: 0, partial: 0, cfun: 1,
      reg: { stat: 1, act: 13 }, reg5g: { stat: 1, act: 13 },
      sig_src: 'nr', sig: { rsrp: -85, rsrq: -9, sinr: 18 },
      nr: { band: 78, bw_mhz: 100, pci: 123, arfcn: 633984 },
      lte: { band: 3, pci: 55, earfcn: 1850, sinr: 12 },
      nr5g: { is_5ga: true, nr_ca: true, ca_count: 3, carriers: [] },
    },
  });
  assert.equal(doc.getElementById('mud-rat').firstChild.nodeValue, '5G-A NSA');
  assert.equal(doc.getElementById('mud-5ga-badge').textContent, '5G-A · 3CC');

  // Scenario C: plain 5G SA (1CC) -> 4G -> absent SIM
  homeView.update({
    info: baseInfo,
    cell: {
      ts: 108, card: 0, partial: 0, cfun: 1,
      reg: { stat: 1, act: 11 }, reg5g: { stat: 1, act: 11 },
      sig_src: 'nr', sig: { rsrp: -90 },
      nr: { band: 78, bw_mhz: 100, pci: 1, arfcn: 633984 }, lte: null,
      nr5g: { is_5ga: false, nr_ca: false, ca_count: 1, carriers: [] },
    },
  });
  assert.equal(doc.getElementById('mud-rat').firstChild.nodeValue, '5G SA');
  assert.equal(doc.getElementById('mud-5ga-badge').hidden, true);

  homeView.update({
    info: baseInfo,
    cell: {
      ts: 110, card: 0, partial: 0, cfun: 1,
      reg: { stat: 1, act: 7 }, reg5g: { stat: 0 },
      sig_src: 'lte', sig: { rsrp: -95 },
      nr: null, lte: { band: 3, pci: 1, earfcn: 1850 }, nr5g: { is_5ga: false },
    },
  });
  assert.equal(doc.getElementById('mud-rat').firstChild.nodeValue, '4G');
  assert.equal(doc.getElementById('mud-5ga-badge').hidden, true);

  homeView.update({
    info: { host: 'bixi-owrt', uptime: 120, modem: { alive: 1, sims: [{ slot: 0, state: 'absent' }] }, wan: {} },
    cell: { ts: 112, card: 0, partial: 0, cfun: 1 },
  });
  assert.equal(doc.getElementById('mud-rat').firstChild.nodeValue, '未插卡');
  assert.equal(doc.getElementById('mud-5ga-badge').hidden, true);

  // Accel RPC failure silently hides strip without crashing
  accelResp = new Error('down');
  netperfResp = new Error('down');
  timers.runAllIntervalsOnce();
  await flushMicrotasks();
  assert.equal(strip.hidden, true);

  // unload cleans up accel timer
  homeView.unload();
  assert.equal(timers.intervals.size, 0, 'home.js unload must clear accel interval');

  console.log('  [PASS] Suite 3: overlay home.js (5G-A SA/NSA, NR-CA, XSS, accel strip, unload)');
}

/* ------------------------------------------------------------------ *
 * Suite 4: euicc.js translations + node --check all LuCI JS files    *
 * ------------------------------------------------------------------ */

function testEuiccAndSyntax() {
  const euiccPath = path.join(REPO, 'bixi/overlay/www/luci-static/resources/view/mu300/euicc.js');
  const esrc = fs.readFileSync(euiccPath, 'utf8');
  for (const key of ['qrtr_service_unavailable', 'channel_open_failed', 'lpac_exec_failed']) {
    assert.ok(esrc.includes(key + ':'), `euicc.js missing errorText key ${key}`);
  }
  for (const phrase of [
    'QRTR 基带 UIM 服务暂不可用，请稍后重试',
    '无法打开 eUICC 逻辑通道，请检查 SIM 卡或稍后重试',
    'eUICC 工具执行失败，请检查系统日志或更新 bixi-lpac',
    'Modem QRTR UIM service is temporarily unavailable',
    'Unable to open an eUICC logical channel',
    'eUICC tool execution failed',
  ]) {
    assert.ok(esrc.includes(phrase), `euicc.js missing translation phrase: ${phrase}`);
  }

  const jsFiles = [];
  function walk(dir) {
    if (!fs.existsSync(dir)) return;
    for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, ent.name);
      if (ent.isDirectory()) walk(full);
      else if (ent.name.endsWith('.js')) jsFiles.push(full);
    }
  }
  walk(path.join(REPO, 'bixi/overlay/www'));
  walk(path.join(REPO, 'openwrt/luci-app-mu300/htdocs/luci-static/resources/view/mu300'));
  assert.ok(jsFiles.length >= 20, `Expected >= 20 JS files checked, got ${jsFiles.length}`);
  for (const f of jsFiles) {
    const r = cp.spawnSync(process.execPath, ['--check', f], { encoding: 'utf8' });
    assert.equal(r.status, 0, `node --check failed for ${f}: ${r.stderr}`);
  }
  console.log(`  [PASS] Suite 4: euicc.js errorText/i18n + node --check (${jsFiles.length} JS files)`);
}

function testStage5R8Cleanups() {
  const menuJson = JSON.parse(fs.readFileSync(path.join(REPO, 'bixi/overlay/usr/share/luci/menu.d/luci-app-mu300.json'), 'utf8'));
  assert.equal(menuJson['admin/modem/at'], undefined, 'AT terminal route must be removed in container mode');
  assert.equal(menuJson['admin/system/android'], undefined, 'Android dualboot route must be removed in container mode');
  assert.ok(menuJson['admin/modem/apn'], 'APN route must remain enabled with dmail backend');

  const homeSrc = fs.readFileSync(path.join(REPO, 'bixi/overlay/www/luci-static/resources/view/mu300/home.js'), 'utf8');
  assert.ok(!homeSrc.includes('mud-btn-reboot'), 'home.js must not expose dead container reboot button');
  assert.ok(!homeSrc.includes('mud-btn-android'), 'home.js must not expose dead dualboot button');
  assert.ok(!homeSrc.includes('AT 适配器不可用'), 'home.js must use QMI bridge wording');

  const devSrc = fs.readFileSync(path.join(REPO, 'bixi/overlay/www/luci-static/resources/view/mu300/device.js'), 'utf8');
  assert.ok(!devSrc.includes('mu300.buttons'), 'device.js must not mount Unisoc physical buttons card');
  assert.ok(!devSrc.includes('mu300.wifi-sleep'), 'device.js must not mount broken Unisoc wifi-sleep card');
  assert.ok(!devSrc.includes('mud-usb-mode-btns'), 'device.js must not render Unisoc USB gadget protocol card');
  assert.ok(devSrc.includes('mu300.network-performance') && devSrc.includes('mu300.nfc'), 'device.js must keep 5G-A accel + NFC + USB role');

  const locksSrc = fs.readFileSync(path.join(REPO, 'bixi/overlay/www/luci-static/resources/view/mu300/locks.js'), 'utf8');
  assert.ok(locksSrc.includes('l.ims_managed'), 'locks.js must render host dmail IMS state');
  assert.ok(!locksSrc.includes('F50 的 NR 频段'), 'locks.js must not contain Unisoc F50 wording');

  const settingsSrc = fs.readFileSync(path.join(REPO, 'bixi/overlay/www/luci-static/resources/view/mu300/settings.js'), 'utf8');
  assert.ok(!settingsSrc.includes('紫光'), 'settings.js must not contain Unisoc branding');
  assert.ok(!settingsSrc.includes('tty_device'), 'settings.js must not expose dead AT serial device fields');

  const smsSrc = fs.readFileSync(path.join(REPO, 'bixi/overlay/www/luci-static/resources/view/mu300/sms.js'), 'utf8');
  assert.ok(!smsSrc.includes('AT+CMGS') && !smsSrc.includes('AT+CMGL'), 'sms.js must use QMI WMS wording');

  console.log('  [PASS] Suite 5: Stage 5 r8 overlay cleanups (menu, home, device, locks, settings, sms)');
}

(async () => {
  console.log('Running LuCI DOM & syntax test suite...');
  await testBixiWifi();
  await testDeviceAccel();
  await testHome5GA();
  testEuiccAndSyntax();
  testStage5R8Cleanups();
  console.log('ALL LUCI DOM TESTS PASSED!');
})().catch((err) => {
  console.error('TEST FAILURE:', err);
  process.exit(1);
});

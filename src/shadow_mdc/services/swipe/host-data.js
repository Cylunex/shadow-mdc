// Synchronous helpers for the isolated interpreter. No native callbacks or network access.
function invalidData() { throw new PluginError("INVALID_ARGUMENT", "不支持的数据或选择器"); }
const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
const bytes = data => typeof data === "string" ? codec.utf8Encode(data)
  : data instanceof Uint8Array ? data : invalidData();
const codec = {
  utf8Encode(text) {
    if (typeof text !== "string") invalidData();
    try { return Uint8Array.from(unescape(encodeURIComponent(text)), ch => ch.charCodeAt(0)); }
    catch { invalidData(); }
  },
  utf8Decode(value) {
    if (!(value instanceof Uint8Array)) invalidData();
    try { return decodeURIComponent(Array.from(value, v => "%" + v.toString(16).padStart(2, "0")).join("")); }
    catch { invalidData(); }
  },
  decodeText(data, charset) {
    if (!/^utf-?8$/i.test(charset)) invalidData();
    return codec.utf8Decode(data);
  },
  hexEncode(data) { return Array.from(bytes(data), b => b.toString(16).padStart(2, "0")).join(""); },
  hexDecode(text) {
    if (typeof text !== "string" || text.length % 2 || /[^a-f0-9]/i.test(text)) invalidData();
    return Uint8Array.from(text.match(/../g) || [], pair => parseInt(pair, 16));
  },
  base64Encode(input, options = {}) {
    const data = bytes(input);
    let result = "";
    for (let i = 0; i < data.length; i += 3) {
      const v = data[i] << 16 | data[i + 1] << 8 | data[i + 2];
      result += alphabet[v >>> 18] + alphabet[(v >>> 12) & 63]
        + (i + 1 < data.length ? alphabet[(v >>> 6) & 63] : "=")
        + (i + 2 < data.length ? alphabet[v & 63] : "=");
    }
    if (options.pad === false) result = result.replace(/=+$/, "");
    return options.urlSafe ? result.replace(/\+/g, "-").replace(/\//g, "_") : result;
  },
  base64Decode(text) {
    if (typeof text !== "string" || !/^[\w+/-]*={0,2}$/.test(text) || (text.includes("=") && text.length % 4)) invalidData();
    const raw = text.replace(/-/g, "+").replace(/_/g, "/").replace(/=+$/, "");
    if (raw.length % 4 === 1) invalidData();
    const data = new Uint8Array(Math.floor(raw.length * 6 / 8));
    let bits = 0, n = 0, v = 0;
    for (const char of raw) {
      v = v << 6 | alphabet.indexOf(char);
      bits += 6;
      if (bits >= 8) { bits -= 8; data[n++] = v >>> bits; }
    }
    return data;
  },
};

const entities = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " " };
const decode = s => s.replace(/&(#x[\da-f]+|#\d+|amp|lt|gt|quot|apos|nbsp);/gi, (all, id) => {
  if (!id.startsWith("#")) return entities[id.toLowerCase()];
  const value = /^#x/i.test(id) ? parseInt(id.slice(2), 16) : Number(id.slice(1));
  return value > 0 && value <= 0x10ffff ? String.fromCodePoint(value) : "\ufffd";
});

// Match common catalog selectors right to left. Reject unsupported syntax instead
// of silently extracting unrelated rows from a page.
function selector(text) {
  const parts = [];
  let s = text.trim();
  while (s.length) {
    const tests = [];
    const tag = /^(\*|[\w-]+)/.exec(s)?.[0];
    if (tag) {
      if (tag !== "*") tests.push(el => el.tag === tag.toLowerCase());
      s = s.slice(tag.length);
    }
    while (s && !/^[\s>]/.test(s)) {
      const token = /^([#.])([\w-]+)|^\[([\w:-]+)(?:\s*([*$^]?=)\s*(?:"([^"]*)"|'([^']*)'|([^\s\]]+)))?\]/.exec(s);
      if (!token) invalidData();
      s = s.slice(token[0].length);
      const [, prefix, name, key, op, double, single, bare] = token;
      const expected = double ?? single ?? bare;
      tests.push(el => {
        if (prefix === "#") return el.attr("id") === name;
        if (prefix === ".") return (el.attr("class") || "").split(/\s+/).includes(name);
        const value = el.attr(key);
        if (value == null || !op) return value != null;
        return op === "=" ? value === expected : op === "^=" ? value.startsWith(expected)
          : op === "$=" ? value.endsWith(expected) : value.includes(expected);
      });
    }
    if (!tag && !tests.length) invalidData();
    s = s.trimStart();
    const child = s.startsWith(">");
    if (child) {
      s = s.slice(1).trimStart();
      if (!s) invalidData();
    }
    parts.push({ match: el => tests.every(test => test(el)), child });
  }
  if (!parts.length || parts.length > 32) invalidData();
  function accepts(el, i) {
    if (!el || !parts[i].match(el)) return false;
    if (i === 0) return true;
    for (let p = el.parent(); p; p = p.parent()) {
      if (accepts(p, i - 1)) return true;
      if (parts[i - 1].child) break;
    }
    return false;
  }
  return el => accepts(el, parts.length - 1);
}

function parseMarkup(source) {
  if (typeof source !== "string" || source.length > 2 ** 21) invalidData();
  const stack = [], nodes = [];
  const clean = s => s.replace(/\s+/g, " ").trim();
  function open(tag, attrs, start, body) {
    if (stack.length > 100 || nodes.length > 24000) invalidData();
    const parent = stack[stack.length - 1];
    const content = [];
    const index = nodes.length;
    const state = { content, end: body, close: body, last: index + 1 };
    const node = {
      tag, parent: () => parent?.node ?? null,
      children: () => content.filter(c => typeof c !== "string"),
      attr: name => attrs[name.toLowerCase()] ?? null, attrs: () => ({ ...attrs }),
      html: () => source.slice(body, state.close), outerHtml: () => source.slice(start, state.end),
      text: () => clean(content.map(c => typeof c === "string" ? c : c.text()).join(" ")),
      ownText: () => clean(content.filter(c => typeof c === "string").join(" ")),
      select: query => {
        if (typeof query !== "string" || query.length > 1024) invalidData();
        const choices = query.split(",").map(selector);
        return nodes.slice(index + 1, state.last).filter(el => choices.some(test => test(el)));
      },
      first: query => node.select(query)[0] ?? null,
      toJSON: invalidData,
    };
    state.node = node;
    nodes.push(node);
    parent?.content.push(node);
    stack.push(state);
    return node;
  }
  function close(close, end) { Object.assign(stack.pop(), { close, end, last: nodes.length }); }
  const root = open("#document", Object.create(null), 0, 0);
  const tokens = /<!--[\s\S]*?-->|<![^>]*>|<\/?[\w:-]+(?:[^>"']|"[^"]*"|'[^']*')*>|[^<]+|</g;
  let token;
  while ((token = tokens.exec(source))) {
    const raw = token[0];
    if (raw.startsWith("<!")) continue;
    const tag = /^<\/?([\w:-]+)/.exec(raw)?.[1].toLowerCase();
    if (!tag) { stack[stack.length - 1].content.push(decode(raw)); continue; }
    if (raw.startsWith("</")) {
      let i = stack.length - 1;
      while (i > 0 && stack[i].node.tag !== tag) i--;
      if (i > 0) while (stack.length > i) close(token.index, tokens.lastIndex);
      continue;
    }
    const attrs = Object.create(null);
    const fields = /([^\s=<>/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
    fields.lastIndex = tag.length + 1;
    let field;
    while ((field = fields.exec(raw))) attrs[field[1].toLowerCase()] = decode(field[2] ?? field[3] ?? field[4] ?? "");
    open(tag, attrs, token.index, tokens.lastIndex);
    if (/^(area|base|br|col|embed|hr|img|input|link|meta|param|source|track|wbr)$/.test(tag) || raw.endsWith("/>")) {
      close(tokens.lastIndex, tokens.lastIndex);
    } else if (tag === "script" || tag === "style") {
      const end = new RegExp("</" + tag + "\\s*>", "ig");
      end.lastIndex = tokens.lastIndex;
      const match = end.exec(source);
      stack[stack.length - 1].content.push(source.slice(tokens.lastIndex, match?.index));
      tokens.lastIndex = match?.index ?? source.length;
    }
  }
  while (stack.length) close(source.length, source.length);
  return root;
}

// Read-only HTTP URL operations used by source adapters. The parent always
// validates the resulting URL independently before attempting a request.
globalThis.URL = class URL {
  constructor(input, base) {
    let value = String(input).trim();
    if (/[\x00-\x1f\\]/.test(value)) invalidData();
    if (!/^[a-z][\w+.-]*:/i.test(value)) {
      if (!base) invalidData();
      const root = new URL(String(base));
      if (value.startsWith("//")) value = root.protocol + value;
      else if (value.startsWith("/")) value = root.origin + value;
      else if (value.startsWith("?")) value = root.origin + root.pathname + value;
      else if (!value || value.startsWith("#")) value = root.origin + root.pathname + root.search + value;
      else value = root.origin + root.pathname.slice(0, root.pathname.lastIndexOf("/") + 1) + value;
    }
    const parsed = /^(https?:)\/\/([a-z0-9._-]+)(?::(\d{1,5}))?(\/[^?#]*)?(\?[^#]*)?(#.*)?$/i.exec(value);
    if (!parsed || Number(parsed[3]) > 65535) invalidData();
    this.protocol = parsed[1].toLowerCase();
    this.hostname = parsed[2].toLowerCase();
    const defaultPort = this.protocol === "https:" ? "443" : "80";
    this.port = parsed[3] && parsed[3] !== defaultPort ? parsed[3] : "";
    this.host = this.hostname + (this.port ? ":" + this.port : "");
    this.origin = this.protocol + "//" + this.host;
    const parts = [];
    for (const segment of (parsed[4] || "/").slice(1).split("/")) {
      if (segment === "..") parts.pop();
      else if (segment !== ".") parts.push(segment);
    }
    this.pathname = "/" + parts.join("/");
    this.search = parsed[5] || "";
    this.hash = parsed[6] || "";
    this.href = this.origin + this.pathname + this.search + this.hash;
    const entries = this.search.slice(1).split("&").filter(Boolean).map(pair => {
      const split = pair.indexOf("=");
      return (split < 0 ? [pair, ""] : [pair.slice(0, split), pair.slice(split + 1)])
        .map(part => decodeURIComponent(part.replace(/\+/g, " ")));
    });
    this.searchParams = {
      get: key => entries.find(([name]) => name === key)?.[1] ?? null,
      getAll: key => entries.filter(([name]) => name === key).map(([, value]) => value),
      has: key => entries.some(([name]) => name === key),
    };
  }
  toString() { return this.href; }
};
globalThis.atob = value => Array.from(codec.base64Decode(value), b => String.fromCharCode(b)).join("");

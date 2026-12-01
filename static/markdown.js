export function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

const LANG_ALIASES = {
  py: "python",
  python3: "python",
  js: "javascript",
  jsx: "javascript",
  mjs: "javascript",
  cjs: "javascript",
  ts: "typescript",
  tsx: "typescript",
  sh: "bash",
  zsh: "bash",
  shell: "bash",
  yml: "yaml",
  htm: "html",
  xml: "html",
  svg: "html",
  md: "markdown",
  rs: "rust",
  golang: "go",
  rb: "ruby",
  c: "clike",
  cpp: "clike",
  cc: "clike",
  h: "clike",
  hpp: "clike",
  java: "clike",
  kt: "clike",
  swift: "clike",
};

export function normalizeLanguage(lang) {
  const raw = String(lang || "").trim().toLowerCase();
  if (!raw) {
    return "text";
  }
  return LANG_ALIASES[raw] || raw;
}

const KEYWORDS = {
  python: new Set([
    "and", "as", "assert", "async", "await", "break", "class", "continue",
    "def", "del", "elif", "else", "except", "False", "finally", "for", "from",
    "global", "if", "import", "in", "is", "lambda", "None", "nonlocal", "not",
    "or", "pass", "raise", "return", "True", "try", "while", "with", "yield",
    "match", "case", "self", "cls",
  ]),
  javascript: new Set([
    "async", "await", "break", "case", "catch", "class", "const", "continue",
    "debugger", "default", "delete", "do", "else", "export", "extends", "false",
    "finally", "for", "from", "function", "if", "import", "in", "instanceof",
    "let", "new", "null", "of", "return", "static", "super", "switch", "this",
    "throw", "true", "try", "typeof", "undefined", "var", "void", "while", "yield",
  ]),
  typescript: new Set([
    "abstract", "any", "as", "async", "await", "boolean", "break", "case",
    "catch", "class", "const", "continue", "declare", "default", "delete", "do",
    "else", "enum", "export", "extends", "false", "finally", "for", "from",
    "function", "if", "implements", "import", "in", "infer", "instanceof",
    "interface", "is", "keyof", "let", "module", "namespace", "never", "new",
    "null", "number", "object", "of", "private", "protected", "public",
    "readonly", "return", "static", "string", "super", "switch", "this",
    "throw", "true", "try", "type", "typeof", "undefined", "unknown", "var",
    "void", "while", "yield",
  ]),
  bash: new Set([
    "if", "then", "else", "elif", "fi", "for", "in", "do", "done", "case",
    "esac", "while", "until", "function", "return", "local", "export", "unset",
    "set", "shift", "exit", "true", "false", "echo", "cd", "pwd", "grep", "sed", "awk",
  ]),
  go: new Set([
    "break", "case", "chan", "const", "continue", "default", "defer", "else",
    "fallthrough", "false", "for", "func", "go", "goto", "if", "import",
    "interface", "map", "nil", "package", "range", "return", "select", "struct",
    "switch", "true", "type", "var",
  ]),
  rust: new Set([
    "as", "async", "await", "break", "const", "continue", "crate", "dyn", "else",
    "enum", "extern", "false", "fn", "for", "if", "impl", "in", "let", "loop",
    "match", "mod", "move", "mut", "pub", "ref", "return", "self", "Self",
    "static", "struct", "super", "trait", "true", "type", "unsafe", "use", "where", "while",
  ]),
  sql: new Set([
    "SELECT", "FROM", "WHERE", "INSERT", "INTO", "VALUES", "UPDATE", "SET",
    "DELETE", "CREATE", "TABLE", "ALTER", "DROP", "INDEX", "ON", "JOIN", "LEFT",
    "RIGHT", "INNER", "OUTER", "GROUP", "BY", "ORDER", "LIMIT", "OFFSET", "AS",
    "AND", "OR", "NOT", "NULL", "IS", "IN", "PRIMARY", "KEY", "FOREIGN",
    "REFERENCES", "CASCADE", "DISTINCT", "HAVING", "UNION", "ALL", "PRAGMA",
    "select", "from", "where", "insert", "into", "values", "update", "set",
    "delete", "create", "table", "alter", "drop", "index", "on", "join", "left",
    "right", "inner", "outer", "group", "by", "order", "limit", "offset", "as",
    "and", "or", "not", "null", "is", "in", "primary", "key", "foreign", "pragma",
  ]),
  clike: new Set([
    "auto", "bool", "break", "case", "catch", "char", "class", "const",
    "continue", "default", "do", "double", "else", "enum", "extern", "false",
    "float", "for", "if", "inline", "int", "long", "namespace", "new", "null",
    "nullptr", "private", "protected", "public", "return", "short", "signed",
    "sizeof", "static", "struct", "switch", "template", "this", "throw", "true",
    "try", "typedef", "typename", "unsigned", "using", "virtual", "void", "while",
  ]),
};

const LINE_SLASH_COMMENT = new RegExp("^/\\/.*");
const BLOCK_COMMENT_OPEN = new RegExp("^/\\*");
const BLOCK_COMMENT_CLOSE = new RegExp("\\*/");
const NUMBER_RE = /^(?:0x[0-9a-fA-F]+|0b[01]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/;
const IDENT_RE = /^[A-Za-z_$][A-Za-z0-9_$-]*/;
const PY_IDENT_RE = /^[A-Za-z_][A-Za-z0-9_]*/;

function span(cls, raw) {
  return `<span class="tok-${cls}">${escapeHtml(raw)}</span>`;
}

function highlightJsonLine(line) {
  let out = "";
  let i = 0;
  while (i < line.length) {
    const ch = line[i];
    if (ch === '"') {
      let j = i + 1;
      while (j < line.length) {
        if (line[j] === "\\" && j + 1 < line.length) {
          j += 2;
        } else if (line[j] === '"') {
          j += 1;
          break;
        } else {
          j += 1;
        }
      }
      const token = line.slice(i, j);
      const rest = line.slice(j).trimStart();
      out += span(rest.startsWith(":") ? "prop" : "str", token);
      i = j;
      continue;
    }
    const numMatch = line.slice(i).match(/^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/);
    if (numMatch) {
      out += span("num", numMatch[0]);
      i += numMatch[0].length;
      continue;
    }
    const kwMatch = line.slice(i).match(/^(?:true|false|null)\b/);
    if (kwMatch) {
      out += span("kw", kwMatch[0]);
      i += kwMatch[0].length;
      continue;
    }
    out += escapeHtml(ch);
    i += 1;
  }
  return out;
}

function highlightYamlLine(line) {
  const trimmed = line.trimStart();
  if (trimmed.startsWith("#")) {
    return span("com", line);
  }
  const keyMatch = line.match(/^(\s*(?:-\s+)?)([A-Za-z0-9_.-]+)(\s*:)(.*)$/);
  if (keyMatch) {
    const [, indent, key, colon, val] = keyMatch;
    const valTrim = val.trim();
    let valHtml = escapeHtml(val);
    if (valTrim.startsWith("#")) {
      valHtml = span("com", val);
    } else if (/^(?:true|false|null|~)$/.test(valTrim)) {
      valHtml = span("kw", val);
    } else if (/^-?\d+(?:\.\d+)?$/.test(valTrim)) {
      valHtml = span("num", val);
    } else if (
      (valTrim.startsWith('"') && valTrim.endsWith('"')) ||
      (valTrim.startsWith("'") && valTrim.endsWith("'"))
    ) {
      valHtml = span("str", val);
    }
    return `${escapeHtml(indent)}${span("prop", key)}${escapeHtml(colon)}${valHtml}`;
  }
  return escapeHtml(line);
}

function highlightDiffLine(line) {
  if (line.startsWith("+++") || line.startsWith("---")) {
    return span("kw", line);
  }
  if (line.startsWith("@@")) {
    return span("fn", line);
  }
  if (line.startsWith("+")) {
    return span("str", line);
  }
  if (line.startsWith("-")) {
    return span("op", line);
  }
  return escapeHtml(line);
}

function highlightHtmlLine(line) {
  let out = "";
  let i = 0;
  while (i < line.length) {
    if (line.startsWith("<!--", i)) {
      const end = line.indexOf("-->", i + 4);
      const slice = end === -1 ? line.slice(i) : line.slice(i, end + 3);
      out += span("com", slice);
      i += slice.length;
      continue;
    }
    if (line[i] === "<") {
      const end = line.indexOf(">", i + 1);
      if (end !== -1) {
        const tag = line.slice(i, end + 1);
        const m = tag.match(/^(<\/?)([A-Za-z0-9:_-]+)([\s\S]*?)(\/?>)$/);
        if (m) {
          const [, open, name, attrs, close] = m;
          const attrRe = /([A-Za-z0-9:_-]+)(\s*=\s*)("[^"]*"|'[^']*')/g;
          let highlightedAttrs = "";
          let lastIdx = 0;
          let attrMatch;
          while ((attrMatch = attrRe.exec(attrs)) !== null) {
            if (attrMatch.index > lastIdx) {
              highlightedAttrs += escapeHtml(attrs.slice(lastIdx, attrMatch.index));
            }
            const [, attr, eq, val] = attrMatch;
            highlightedAttrs += `${span("prop", attr)}${escapeHtml(eq)}${span("str", val)}`;
            lastIdx = attrMatch.index + attrMatch[0].length;
          }
          if (lastIdx < attrs.length) {
            highlightedAttrs += escapeHtml(attrs.slice(lastIdx));
          }
          out += `${escapeHtml(open)}${span("kw", name)}${highlightedAttrs}${escapeHtml(close)}`;
          i = end + 1;
          continue;
        }
      }
    }
    out += escapeHtml(line[i]);
    i += 1;
  }
  return out;
}

function highlightCssLine(line, state) {
  if (state.inBlockComment) {
    const closeMatch = line.match(BLOCK_COMMENT_CLOSE);
    if (!closeMatch) {
      return span("com", line);
    }
    const endIdx = closeMatch.index + 2;
    state.inBlockComment = false;
    return span("com", line.slice(0, endIdx)) + highlightCssLine(line.slice(endIdx), state);
  }
  const openIdx = line.search(BLOCK_COMMENT_OPEN);
  if (openIdx !== -1) {
    const before = line.slice(0, openIdx);
    const rest = line.slice(openIdx);
    const closeMatch = rest.slice(2).match(BLOCK_COMMENT_CLOSE);
    if (!closeMatch) {
      state.inBlockComment = true;
      return highlightCssLine(before, state) + span("com", rest);
    }
    const endIdx = 2 + closeMatch.index + 2;
    return (
      highlightCssLine(before, state) +
      span("com", rest.slice(0, endIdx)) +
      highlightCssLine(rest.slice(endIdx), state)
    );
  }
  const propMatch = line.match(/^(\s*)([A-Za-z-]+)(\s*:\s*)(.+)$/);
  if (propMatch && !line.includes("{")) {
    const [, indent, prop, colon, val] = propMatch;
    return `${escapeHtml(indent)}${span("prop", prop)}${escapeHtml(colon)}${span("str", val)}`;
  }
  if (line.includes("{") || line.trimStart().startsWith("@")) {
    return span("fn", line);
  }
  return escapeHtml(line);
}

function highlightCodeLine(line, lang, state) {
  if (lang === "json") {
    return highlightJsonLine(line);
  }
  if (lang === "yaml") {
    return highlightYamlLine(line);
  }
  if (lang === "diff") {
    return highlightDiffLine(line);
  }
  if (lang === "html") {
    return highlightHtmlLine(line);
  }
  if (lang === "css") {
    return highlightCssLine(line, state);
  }
  if (lang === "text" || lang === "markdown") {
    return escapeHtml(line);
  }

  const kwSet = KEYWORDS[lang] || KEYWORDS.javascript;
  const usesHashComment = lang === "python" || lang === "bash" || lang === "ruby";
  const usesDashComment = lang === "sql";
  const usesSlashComment = !usesHashComment && !usesDashComment;
  const identRe = lang === "python" ? PY_IDENT_RE : IDENT_RE;

  let out = "";
  let i = 0;

  while (i < line.length) {
    if (state.inBlockComment) {
      const rest = line.slice(i);
      const closeMatch = rest.match(BLOCK_COMMENT_CLOSE);
      if (!closeMatch) {
        out += span("com", rest);
        return out;
      }
      const endLen = closeMatch.index + 2;
      out += span("com", rest.slice(0, endLen));
      state.inBlockComment = false;
      i += endLen;
      continue;
    }

    const rest = line.slice(i);
    const ch = line[i];

    if (usesHashComment && ch === "#") {
      out += span("com", rest);
      break;
    }
    if (usesDashComment && rest.startsWith("--")) {
      out += span("com", rest);
      break;
    }
    if (usesSlashComment && LINE_SLASH_COMMENT.test(rest)) {
      out += span("com", rest);
      break;
    }
    if (usesSlashComment && BLOCK_COMMENT_OPEN.test(rest)) {
      const closeMatch = rest.slice(2).match(BLOCK_COMMENT_CLOSE);
      if (!closeMatch) {
        state.inBlockComment = true;
        out += span("com", rest);
        break;
      }
      const endLen = 2 + closeMatch.index + 2;
      out += span("com", rest.slice(0, endLen));
      i += endLen;
      continue;
    }

    if (ch === '"' || ch === "'" || ch === "`") {
      let j = i + 1;
      while (j < line.length) {
        if (line[j] === "\\" && j + 1 < line.length) {
          j += 2;
        } else if (line[j] === ch) {
          j += 1;
          break;
        } else {
          j += 1;
        }
      }
      out += span("str", line.slice(i, j));
      i = j;
      continue;
    }

    if (lang === "python" && ch === "@" && (i === 0 || /^\s+$/.test(line.slice(0, i)))) {
      const decMatch = rest.match(/^@[A-Za-z_][A-Za-z0-9_.]*/);
      if (decMatch) {
        out += span("fn", decMatch[0]);
        i += decMatch[0].length;
        continue;
      }
    }

    if (/\d/.test(ch) && (i === 0 || !/[A-Za-z0-9_$]/.test(line[i - 1]))) {
      const numMatch = rest.match(NUMBER_RE);
      if (numMatch) {
        out += span("num", numMatch[0]);
        i += numMatch[0].length;
        continue;
      }
    }

    const idMatch = rest.match(identRe);
    if (idMatch) {
      const word = idMatch[0];
      const nextChar = line[i + word.length];
      if (kwSet.has(word)) {
        out += span("kw", word);
      } else if (nextChar === "(") {
        out += span("fn", word);
      } else if (/^[A-Z][A-Za-z0-9_]*$/.test(word) && word.length > 1) {
        out += span("type", word);
      } else {
        out += escapeHtml(word);
      }
      i += word.length;
      continue;
    }

    out += escapeHtml(ch);
    i += 1;
  }

  return out;
}

export function highlightCodeLines(code, language = "text") {
  const lang = normalizeLanguage(language);
  const rawLines = String(code ?? "").replace(/\r\n/g, "\n").split("\n");
  const state = { inBlockComment: false };
  return rawLines.map((line) => highlightCodeLine(line, lang, state));
}

export function highlightCode(code, language = "text") {
  return highlightCodeLines(code, language).join("\n");
}

function isSafeExternalHref(href) {
  const clean = String(href || "").trim().toLowerCase();
  if (!clean) {
    return false;
  }
  return (
    clean.startsWith("https://") ||
    clean.startsWith("http://") ||
    clean.startsWith("mailto:") ||
    clean.startsWith("#")
  );
}

function parseLocalFileHref(href) {
  let raw = String(href || "").trim();
  if (!raw || raw.startsWith("#") || raw.startsWith("//")) {
    return null;
  }
  const lower = raw.toLowerCase();
  if (lower.startsWith("file://")) {
    raw = raw.slice(7);
    try {
      raw = decodeURIComponent(raw);
    } catch {
      return null;
    }
  } else if (/^[a-z][a-z0-9+.-]*:/i.test(raw)) {
    return null;
  }

  let lineStart = null;
  let lineEnd = null;
  const hashMatch = raw.match(/#L(\d+)(?:-L?(\d+))?$/i);
  if (hashMatch) {
    lineStart = Number(hashMatch[1]);
    lineEnd = hashMatch[2] ? Number(hashMatch[2]) : lineStart;
    raw = raw.slice(0, hashMatch.index);
  } else {
    const colonMatch = raw.match(/:(\d+)(?:-(\d+))?$/);
    if (colonMatch) {
      lineStart = Number(colonMatch[1]);
      lineEnd = colonMatch[2] ? Number(colonMatch[2]) : lineStart;
      raw = raw.slice(0, colonMatch.index);
    }
  }

  raw = raw.split("?")[0].split("#")[0].trim();
  if (!raw || raw.includes("..")) {
    return null;
  }
  return { path: raw, lineStart, lineEnd };
}

function renderInline(text) {
  const codeSpans = [];
  const withPlaceholders = String(text || "").replace(/`([^`\n]+)`/g, (_, code) => {
    const token = `\u0000CODE${codeSpans.length}\u0000`;
    codeSpans.push(`<code class="md-inline-code">${escapeHtml(code)}</code>`);
    return token;
  });

  let html = escapeHtml(withPlaceholders);

  html = html.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, href) => {
    const unescapedHref = href.replace(/&amp;/g, "&");
    if (isSafeExternalHref(unescapedHref)) {
      return `<a class="md-link" href="${escapeHtml(unescapedHref)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    }
    const localFile = parseLocalFileHref(unescapedHref);
    if (localFile) {
      const lineAttrs = localFile.lineStart
        ? ` data-line-start="${localFile.lineStart}" data-line-end="${localFile.lineEnd || localFile.lineStart}"`
        : "";
      return `<button type="button" class="md-link md-file-link" data-action="open-file" data-path="${escapeHtml(localFile.path)}"${lineAttrs}>${label}</button>`;
    }
    return label;
  });

  html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/__([^_]+)__/g, "<strong>$1</strong>");
  html = html.replace(/~~([^~]+)~~/g, "<del>$1</del>");
  html = html.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");

  for (let i = 0; i < codeSpans.length; i += 1) {
    html = html.replace(`\u0000CODE${i}\u0000`, codeSpans[i]);
  }
  return html;
}

function renderCodeBlock(code, lang) {
  const normalized = normalizeLanguage(lang);
  const displayLang = lang ? escapeHtml(lang) : "text";
  const highlighted = highlightCode(code, normalized);
  return `
    <div class="md-code-block">
      <div class="md-code-header">
        <span class="md-code-lang">${displayLang}</span>
        <button type="button" class="md-copy-btn" data-action="copy-code">Copy</button>
      </div>
      <pre class="md-pre"><code>${highlighted}</code></pre>
    </div>
  `;
}

function parseTableRow(line) {
  const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return trimmed.split("|").map((cell) => cell.trim());
}

function isTableSeparator(line) {
  const trimmed = line.trim();
  if (!trimmed.includes("-")) {
    return false;
  }
  return /^\|?[\s:-]+(?:\|[\s:-]+)+\|?$/.test(trimmed);
}

export function renderMarkdown(markdownText) {
  const source = String(markdownText ?? "").replace(/\r\n/g, "\n");
  if (!source.trim()) {
    return "";
  }

  const lines = source.split("\n");
  const blocks = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    const fenceMatch = line.match(/^\s*```([^\s`]*)\s*$/);
    if (fenceMatch) {
      const lang = fenceMatch[1] || "";
      const codeLines = [];
      i += 1;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length && /^\s*```\s*$/.test(lines[i])) {
        i += 1;
      }
      blocks.push(renderCodeBlock(codeLines.join("\n"), lang));
      continue;
    }

    const headingMatch = line.match(/^(#{1,6})\s+(.+)$/);
    if (headingMatch) {
      const level = headingMatch[1].length;
      blocks.push(`<h${level} class="md-h md-h${level}">${renderInline(headingMatch[2])}</h${level}>`);
      i += 1;
      continue;
    }

    if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      blocks.push(`<hr class="md-hr">`);
      i += 1;
      continue;
    }

    if (trimmed.startsWith(">")) {
      const quoteLines = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i += 1;
      }
      blocks.push(`<blockquote class="md-quote">${renderMarkdown(quoteLines.join("\n"))}</blockquote>`);
      continue;
    }

    if (
      trimmed.includes("|") &&
      i + 1 < lines.length &&
      isTableSeparator(lines[i + 1])
    ) {
      const headers = parseTableRow(line);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().includes("|") && lines[i].trim() !== "") {
        bodyRows.push(parseTableRow(lines[i]));
        i += 1;
      }
      const headHtml = headers.map((h) => `<th>${renderInline(h)}</th>`).join("");
      const bodyHtml = bodyRows
        .map((row) => `<tr>${headers.map((_, idx) => `<td>${renderInline(row[idx] || "")}</td>`).join("")}</tr>`)
        .join("");
      blocks.push(
        `<div class="md-table-wrap"><table class="md-table"><thead><tr>${headHtml}</tr></thead><tbody>${bodyHtml}</tbody></table></div>`
      );
      continue;
    }

    if (/^\s*[-*+]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        items.push(`<li>${renderInline(lines[i].replace(/^\s*[-*+]\s+/, ""))}</li>`);
        i += 1;
      }
      blocks.push(`<ul class="md-list">${items.join("")}</ul>`);
      continue;
    }

    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${renderInline(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
        i += 1;
      }
      blocks.push(`<ol class="md-list">${items.join("")}</ol>`);
      continue;
    }

    const paraLines = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !/^\s*```/.test(lines[i]) &&
      !/^#{1,6}\s+/.test(lines[i]) &&
      !lines[i].trim().startsWith(">") &&
      !/^\s*[-*+]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) &&
      !/^(?:-{3,}|\*{3,}|_{3,})$/.test(lines[i].trim())
    ) {
      paraLines.push(lines[i]);
      i += 1;
    }
    blocks.push(`<p class="md-p">${paraLines.map((l) => renderInline(l)).join("<br>")}</p>`);
  }

  return blocks.join("");
}

export function renderUserPrompt(text) {
  const escaped = escapeHtml(text ?? "");
  const mentionRe = /(^|[\s(])@([A-Za-z0-9_./-]+(?::L\d+(?:-L?\d+)?)?)/g;
  const linked = escaped.replace(mentionRe, (full, prefix, ref) => {
    const parts = ref.match(/^(.+?)(?::L(\d+)(?:-L?(\d+))?)?$/);
    if (!parts) {
      return full;
    }
    const filePath = parts[1];
    if (!filePath.includes("/") && !filePath.includes(".")) {
      return full;
    }
    const lineStart = parts[2] || "";
    const lineEnd = parts[3] || lineStart;
    return `${prefix}<button type="button" class="chat-mention-chip" data-action="open-file" data-path="${filePath}" data-line-start="${lineStart}" data-line-end="${lineEnd}">@${ref}</button>`;
  });
  return linked.replace(/\n/g, "<br>");
}

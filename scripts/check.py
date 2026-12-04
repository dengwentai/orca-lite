#!/usr/bin/env python3
from __future__ import annotations

import ast
import io
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import time
import tokenize
from typing import Dict, List, Optional, Set, Tuple

_EXCLUDED_DIRS = frozenset({".git", "__pycache__", ".venv", "venv", "node_modules", ".mypy_cache", ".pytest_cache"})
_EXECUTABLE_SCRIPTS = frozenset({"bin/orca-ctl", "scripts/check.py"})
_ALLOWED_XML_URLS = frozenset({
    "http://www.w3.org/2000/svg",
    "http://www.w3.org/1999/xhtml",
    "http://www.w3.org/1999/xlink",
})
_EXTERNAL_URL_RE = re.compile(r"""https?://[^\s"'`<>)]+""", re.IGNORECASE)
_BACKDROP_FILTER_RE = re.compile(r"backdrop-filter", re.IGNORECASE)
_NATIVE_DIALOG_RE = re.compile(
    r"(?:(?P<obj>\b(?:window|globalThis|self)\.)|(?<![.\w$]))\b(?P<name>alert|confirm|prompt)\s*\("
)
_DECL_PREFIX_RE = re.compile(r"\b(?:function|async|get|set|static)\s+$")
_JS_CONTROL_PAREN_KEYWORDS = frozenset({"if", "while", "for", "with"})
_CSS_DEF_VAR_RE = re.compile(r"(--[a-zA-Z0-9_-]+)\s*:")
_CSS_USE_VAR_RE = re.compile(r"var\(\s*(--[a-zA-Z0-9_-]+)")
_JS_SET_PROP_VAR_RE = re.compile(r"""setProperty\(\s*["'](--[a-zA-Z0-9_-]+)["']""")
_HTML_ID_RE = re.compile(r"""\bid=["']([^"']+)["']""")
_JS_GET_BY_ID_RE = re.compile(r"""document\.getElementById\(\s*["']([^"']+)["']\s*\)""")
_CSS_SCAN_RE = re.compile(
    r"""(?P<str>'(?:\\[\s\S]|[^'\\])*'|"(?:\\[\s\S]|[^"\\])*")|(?P<comment>/\*[\s\S]*?(?:\*/|$))"""
)
_JS_SPECIAL_RE = re.compile(
    r"""(?P<lcomment>//[^\n]*)"""
    r"""|(?P<bcomment>/\*[\s\S]*?(?:\*/|$))"""
    r"""|(?P<str>'(?:\\[\s\S]|[^'\\\n])*'|"(?:\\[\s\S]|[^"\\\n])*")"""
    r"""|(?P<sym>[`/])"""
)
_JS_TPL_EXPR_RE = re.compile(
    r"""(?P<lcomment>//[^\n]*)"""
    r"""|(?P<bcomment>/\*[\s\S]*?(?:\*/|$))"""
    r"""|(?P<str>'(?:\\[\s\S]|[^'\\\n])*'|"(?:\\[\s\S]|[^"\\\n])*")"""
    r"""|(?P<sym>[`/{}])"""
)
_JS_PREV_TOK_RE = re.compile(
    r"""(?:\+\+|--|=>|[A-Za-z_$][A-Za-z0-9_$]*|[0-9][0-9A-Za-z._]*|[^ \t\r\n])[ \t\r\n]*$"""
)
_JS_TPL_RE = re.compile(r"""\\[\s\S]|`|\$\{""")
_JS_REGEX_RE = re.compile(r"""(?:/(?:\\.|\[(?:\\.|[^\]\n])*\]|[^/\\\n\[])*/[A-Za-z]*)""")
_JS_REGEX_PREV_KEYWORDS = frozenset({
    "return",
    "throw",
    "case",
    "delete",
    "void",
    "typeof",
    "in",
    "instanceof",
    "new",
    "of",
    "await",
    "yield",
    "else",
    "do",
})


def _stdlib_module_names() -> Set[str]:
    if hasattr(sys, "stdlib_module_names"):
        return set(sys.stdlib_module_names)
    names: Set[str] = set(sys.builtin_module_names)
    for key in ("stdlib", "platstdlib"):
        raw = sysconfig.get_path(key)
        if not raw:
            continue
        base = Path(raw).resolve()
        for scan_dir in (base, base / "lib-dynload"):
            if not scan_dir.is_dir():
                continue
            for child in scan_dir.iterdir():
                if child.name in ("site-packages", "dist-packages", "__pycache__", "lib-dynload"):
                    continue
                if child.is_dir() and (child / "__init__.py").is_file():
                    names.add(child.name)
                elif child.is_file() and child.suffix in (".py", ".so", ".pyd"):
                    names.add(child.stem.split(".")[0])
    return names


def _iter_repo_files(base: Path, suffix: str, *, exclude_vendor: bool = False) -> List[Path]:
    found: List[Path] = []
    for path in sorted(base.rglob(f"*{suffix}")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(base).parts
        if any(part in _EXCLUDED_DIRS for part in rel_parts):
            continue
        if exclude_vendor and "vendor" in rel_parts:
            continue
        found.append(path)
    return found


def _python_files(root: Path) -> List[Path]:
    files = _iter_repo_files(root, ".py")
    ctl = root / "bin" / "orca-ctl"
    if ctl.is_file() and ctl not in files:
        files.append(ctl)
    return sorted(files)


def _runtime_python_files(root: Path) -> List[Path]:
    files: List[Path] = []
    pkg_dir = root / "orca_web"
    if pkg_dir.is_dir():
        files.extend(_iter_repo_files(pkg_dir, ".py"))
    for rel in ("orca_web.py", "bin/orca-ctl", "scripts/check.py"):
        candidate = root / rel
        if candidate.is_file():
            files.append(candidate)
    return sorted(set(files))


def scan_css_comments(text: str) -> List[Tuple[int, str]]:
    if "/*" not in text:
        return []
    comments: List[Tuple[int, str]] = []
    for match in _CSS_SCAN_RE.finditer(text):
        raw = match.group("comment")
        if raw is not None:
            line_no = text.count("\n", 0, match.start()) + 1
            comments.append((line_no, raw[:40].splitlines()[0]))
    return comments


def _is_after_control_paren(out_chunks: List[str]) -> bool:
    buf = "".join(out_chunks)
    i = len(buf) - 1
    while i >= 0 and buf[i] in " \t\r\n":
        i -= 1
    if i < 0 or buf[i] != ")":
        return False
    depth = 1
    i -= 1
    while i >= 0 and depth > 0:
        ch = buf[i]
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
        i -= 1
    if depth != 0:
        return False
    while i >= 0 and buf[i] in " \t\r\n":
        i -= 1
    end = i + 1
    while i >= 0 and (buf[i].isalnum() or buf[i] in ("_", "$")):
        i -= 1
    return buf[i + 1 : end] in _JS_CONTROL_PAREN_KEYWORDS


def _is_native_dialog_call(stripped: str, match: re.Match) -> bool:
    if not match.group("obj"):
        prefix = stripped[max(0, match.start() - 24) : match.start()]
        if _DECL_PREFIX_RE.search(prefix):
            return False
        depth = 1
        idx = match.end()
        n = len(stripped)
        while idx < n and depth > 0:
            ch = stripped[idx]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            idx += 1
        while idx < n and stripped[idx] in " \t\r\n":
            idx += 1
        if idx < n and stripped[idx] == "{":
            return False
    return True


def _classify_js_prev_token(chunk: str, fallback: str) -> str:
    m = _JS_PREV_TOK_RE.search(chunk)
    if m is None:
        return fallback
    tok = m.group(0).strip()
    if tok in ("++", "--"):
        return "incdec"
    if tok == "=>":
        return "op"
    if tok in (")", "]"):
        return "close"
    if tok[0].isalpha() or tok[0] in ("_", "$"):
        return tok if tok in _JS_REGEX_PREV_KEYWORDS else "ident"
    if tok[0].isdigit():
        return "num"
    return "op"


def scan_js(text: str) -> Tuple[List[Tuple[int, str]], str]:
    comments: List[Tuple[int, str]] = []
    out: List[str] = []
    n = len(text)
    pos = 0
    line = 1
    prev_token = ""
    template_braces: List[int] = []

    def _scan_template_tail(idx: int, cur_line: int) -> Tuple[int, int, str]:
        while idx < n:
            m = _JS_TPL_RE.search(text, idx)
            if m is None:
                chunk = text[idx:]
                nl = chunk.count("\n")
                cur_line += nl
                out.append("\n" * nl if nl else " ")
                return n, cur_line, "lit"
            chunk = text[idx : m.start()]
            nl = chunk.count("\n")
            cur_line += nl
            if nl:
                out.append("\n" * nl)
            tok = m.group(0)
            if tok[0] == "\\":
                if len(tok) > 1 and tok[1] == "\n":
                    cur_line += 1
                    out.append("\n")
                idx = m.end()
                continue
            if tok == "`":
                out.append("`")
                return m.end(), cur_line, "lit"
            template_braces.append(0)
            out.append("${")
            return m.end(), cur_line, "op"
        return n, cur_line, "lit"

    while pos < n:
        pattern = _JS_TPL_EXPR_RE if template_braces else _JS_SPECIAL_RE
        match = pattern.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break

        if match.start() > pos:
            between = text[pos : match.start()]
            out.append(between)
            line += between.count("\n")
            if match.lastgroup == "sym" and match.group(0) == "/":
                prev_token = _classify_js_prev_token(between, prev_token)

        kind = match.lastgroup
        raw = match.group(0)
        pos = match.end()

        if kind == "lcomment":
            comments.append((line, raw[:40]))
            out.append(" ")
        elif kind == "bcomment":
            comments.append((line, raw[:40].splitlines()[0]))
            nl = raw.count("\n")
            line += nl
            out.append("\n" * nl if nl else " ")
        elif kind == "str":
            nl = raw.count("\n")
            line += nl
            out.append(raw[0] + ("\n" * nl) + raw[0])
            prev_token = "lit"
        elif kind == "sym":
            if raw == "`":
                out.append("`")
                pos, line, prev_token = _scan_template_tail(pos, line)
            elif raw == "/":
                can_regex = (
                    prev_token in ("", "op")
                    or prev_token in _JS_REGEX_PREV_KEYWORDS
                    or (prev_token == "close" and _is_after_control_paren(out))
                )
                if can_regex:
                    rx = _JS_REGEX_RE.match(text, pos - 1)
                    if rx is not None:
                        out.append("//")
                        pos = rx.end()
                        prev_token = "lit"
                    else:
                        out.append("/")
                        prev_token = "op"
                else:
                    out.append("/")
                    prev_token = "op"
            elif raw == "{":
                if template_braces:
                    template_braces[-1] += 1
                out.append("{")
                prev_token = "op"
            elif raw == "}":
                if template_braces and template_braces[-1] == 0:
                    template_braces.pop()
                    out.append("}")
                    pos, line, prev_token = _scan_template_tail(pos, line)
                else:
                    if template_braces:
                        template_braces[-1] -= 1
                    out.append("}")
                    prev_token = "close"

    return comments, "".join(out)


def check_python_syntax_and_imports(
    root: Path,
    source_cache: Optional[Dict[Path, str]] = None,
) -> List[str]:
    errors: List[str] = []
    stdlib_names = _stdlib_module_names()
    runtime_set = set(_runtime_python_files(root))

    for path in _python_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
            if source_cache is not None:
                source_cache[path] = source
            tree = ast.parse(source, filename=rel, feature_version=(3, 8))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            errors.append(f"[py38-syntax] {rel}: {exc}")
            continue

        if path not in runtime_set:
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top != "orca_web" and top not in stdlib_names:
                        errors.append(f"[stdlib-only] {rel}:{node.lineno}: disallowed import '{alias.name}'")
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0 or not node.module:
                    continue
                top = node.module.split(".", 1)[0]
                if top != "orca_web" and top not in stdlib_names:
                    errors.append(f"[stdlib-only] {rel}:{node.lineno}: disallowed import from '{node.module}'")
    return errors


def check_zero_comments(
    root: Path,
    source_cache: Optional[Dict[Path, str]] = None,
    js_scan_cache: Optional[Dict[Path, Tuple[List[Tuple[int, str]], str]]] = None,
) -> List[str]:
    errors: List[str] = []
    for path in _python_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            source = source_cache.get(path) if source_cache is not None else None
            if source is None:
                source = path.read_text(encoding="utf-8")
            if "#" not in source:
                continue
            for tok in tokenize.generate_tokens(io.StringIO(source).readline):
                if tok.type != tokenize.COMMENT:
                    continue
                if rel in _EXECUTABLE_SCRIPTS and tok.start[0] == 1 and tok.string.startswith("#!"):
                    continue
                errors.append(f"[no-comments] {rel}:{tok.start[0]}: {tok.string}")
        except (OSError, tokenize.TokenError) as exc:
            errors.append(f"[no-comments] {rel}: {exc}")

    static_dir = root / "static"
    if static_dir.is_dir():
        for path in _iter_repo_files(static_dir, ".js", exclude_vendor=True):
            rel = path.relative_to(root).as_posix()
            text = path.read_text(encoding="utf-8")
            scanned = scan_js(text)
            if js_scan_cache is not None:
                js_scan_cache[path] = scanned
            for line_no, snippet in scanned[0]:
                errors.append(f"[no-comments] {rel}:{line_no}: {snippet}")
        for path in _iter_repo_files(static_dir, ".css", exclude_vendor=True):
            rel = path.relative_to(root).as_posix()
            for line_no, snippet in scan_css_comments(path.read_text(encoding="utf-8")):
                errors.append(f"[no-comments] {rel}:{line_no}: {snippet}")
    return errors


def check_frontend_constraints(
    root: Path,
    js_scan_cache: Optional[Dict[Path, Tuple[List[Tuple[int, str]], str]]] = None,
) -> List[str]:
    errors: List[str] = []
    static_dir = root / "static"
    if not static_dir.is_dir():
        return errors

    for ext in (".css", ".html", ".js", ".svg"):
        for path in _iter_repo_files(static_dir, ext, exclude_vendor=True):
            rel = path.relative_to(root).as_posix()
            text = path.read_text(encoding="utf-8")
            if ext in (".css", ".html", ".js"):
                for match in _BACKDROP_FILTER_RE.finditer(text):
                    line_no = text.count("\n", 0, match.start()) + 1
                    errors.append(f"[no-backdrop-filter] {rel}:{line_no}: disallowed backdrop-filter")
            for match in _EXTERNAL_URL_RE.finditer(text):
                url = match.group(0).rstrip(".,;:")
                if url in _ALLOWED_XML_URLS:
                    continue
                line_no = text.count("\n", 0, match.start()) + 1
                errors.append(f"[offline-only] {rel}:{line_no}: external URL '{url}'")
            if ext == ".js":
                cached = js_scan_cache.get(path) if js_scan_cache is not None else None
                stripped = cached[1] if cached is not None else scan_js(text)[1]
                for match in _NATIVE_DIALOG_RE.finditer(stripped):
                    if not _is_native_dialog_call(stripped, match):
                        continue
                    line_no = stripped.count("\n", 0, match.start()) + 1
                    errors.append(f"[no-native-dialog] {rel}:{line_no}: disallowed native '{match.group('name')}()'")
    return errors


def check_css_vars(root: Path) -> List[str]:
    errors: List[str] = []
    css_path = root / "static" / "styles.css"
    if not css_path.is_file():
        return errors
    css_text = css_path.read_text(encoding="utf-8")
    defined = set(_CSS_DEF_VAR_RE.findall(css_text))
    static_dir = root / "static"
    for js_path in _iter_repo_files(static_dir, ".js", exclude_vendor=True):
        defined.update(_JS_SET_PROP_VAR_RE.findall(js_path.read_text(encoding="utf-8")))
    for match in _CSS_USE_VAR_RE.finditer(css_text):
        var_name = match.group(1)
        if var_name not in defined:
            line_no = css_text.count("\n", 0, match.start()) + 1
            errors.append(f"[css-var] static/styles.css:{line_no}: undefined CSS variable '{var_name}'")
    return errors


def check_dom_id_parity(root: Path) -> List[str]:
    errors: List[str] = []
    html_path = root / "static" / "index.html"
    static_dir = root / "static"
    if not html_path.is_file() or not static_dir.is_dir():
        return errors
    html_ids = set(_HTML_ID_RE.findall(html_path.read_text(encoding="utf-8")))
    for js_path in _iter_repo_files(static_dir, ".js", exclude_vendor=True):
        rel = js_path.relative_to(root).as_posix()
        text = js_path.read_text(encoding="utf-8")
        for match in _JS_GET_BY_ID_RE.finditer(text):
            dom_id = match.group(1)
            if dom_id not in html_ids:
                line_no = text.count("\n", 0, match.start()) + 1
                errors.append(f"[dom-id] {rel}:{line_no}: element id '{dom_id}' not found in static/index.html")
    return errors


def check_js_syntax(root: Path) -> List[str]:
    node_bin = shutil.which("node")
    if not node_bin:
        return []
    static_dir = root / "static"
    if not static_dir.is_dir():
        return []
    errors: List[str] = []
    for js_path in _iter_repo_files(static_dir, ".js", exclude_vendor=True):
        rel = js_path.relative_to(root).as_posix()
        proc = subprocess.run(
            [node_bin, "--input-type=module", "--check"],
            input=js_path.read_text(encoding="utf-8"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "syntax error").strip().splitlines()[0]
            errors.append(f"[js-syntax] {rel}: {detail}")
    return errors


def run_checks(root: Path) -> List[str]:
    source_cache: Dict[Path, str] = {}
    js_scan_cache: Dict[Path, Tuple[List[Tuple[int, str]], str]] = {}
    errors: List[str] = []
    errors.extend(check_python_syntax_and_imports(root, source_cache=source_cache))
    errors.extend(check_zero_comments(root, source_cache=source_cache, js_scan_cache=js_scan_cache))
    errors.extend(check_frontend_constraints(root, js_scan_cache=js_scan_cache))
    errors.extend(check_css_vars(root))
    errors.extend(check_dom_id_parity(root))
    errors.extend(check_js_syntax(root))
    return errors


def main() -> int:
    t0 = time.monotonic()
    root = Path(__file__).resolve().parent.parent
    errors = run_checks(root)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        print(f"Hygiene check FAILED ({len(errors)} issue(s)) in {elapsed_ms:.1f}ms", file=sys.stderr)
        return 1
    print(f"Hygiene check PASSED in {elapsed_ms:.1f}ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())

from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from typing import Any, List
from unittest import mock


def _load_check_module() -> Any:
    check_path = Path(__file__).resolve().parent.parent / "scripts" / "check.py"
    spec = importlib.util.spec_from_file_location("orca_hygiene_check", str(check_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestEngineeringHygieneGate(unittest.TestCase):
    def test_repo_passes_all_hygiene_checks(self) -> None:
        checker = _load_check_module()
        repo_root = Path(__file__).resolve().parent.parent
        errors = checker.run_checks(repo_root)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_scanners_detect_violations_and_avoid_false_positives(self) -> None:
        checker = _load_check_module()
        tmp = Path(tempfile.mkdtemp(prefix="orca_hygiene_test_"))
        try:
            (tmp / "orca_lite").mkdir()
            (tmp / "static" / "vendor").mkdir(parents=True)

            (tmp / "orca_lite" / "bad_py.py").write_text(
                "import requests\n# bad comment\nmatch 1:\n    case 1:\n        pass\n",
                encoding="utf-8",
            )
            (tmp / "orca_lite" / "bad_import.py").write_text(
                'import requests\n# stray comment\nx = """a\\""""  # hidden quote "\n',
                encoding="utf-8",
            )
            (tmp / "static" / "index.html").write_text(
                '<!doctype html><html><body><div id="real-el"></div></body></html>\n',
                encoding="utf-8",
            )
            (tmp / "static" / "styles.css").write_text(
                ":root { --ok: #fff; }\n"
                "/* css comment */\n"
                ".a { color: var(--ok); width: var(--dyn); border: 1px solid var(--danger); backdrop-filter: blur(4px); }\n",
                encoding="utf-8",
            )
            (tmp / "static" / "app.js").write_text(
                'const urlPrefix = "https://";\n'
                'const strComment = "// not a comment";\n'
                'const regex = /https?:\\/\\/foo/g;\n'
                'const tpl = `/* inside template */ ${1 / 2 / 3}`;\n'
                'const fakeDialog = "alert(1)";\n'
                'obj.confirm("method call ok");\n'
                'confirmAction("ident ok");\n'
                'const objMethod = { confirm(x) { return x; } };\n'
                'class Box { alert(x) { return x; } }\n'
                'function prompt(x) { return x; }\n'
                'if (cond) /[//]/.test("a") && /[/*]/.test("b");\n'
                'el.style.setProperty("--dyn", "10px");\n'
                'document.getElementById("real-el");\n'
                'document.getElementById("ghost-el");\n'
                'const badUrl = "https://cdn.example.com/lib.js";\n'
                '// real js comment\n'
                'alert("bad");\n'
                'window.confirm("bad2");\n'
                'if (confirm("bad3")) { doIt(); }\n',
                encoding="utf-8",
            )
            (tmp / "static" / "icons.svg").write_text(
                '<svg xmlns="http://www.w3.org/2000/svg"></svg>\n',
                encoding="utf-8",
            )
            (tmp / "static" / "vendor" / "lib.js").write_text(
                '/* vendor comment https://example.com */\nalert("vendor");\n',
                encoding="utf-8",
            )

            errors = checker.run_checks(tmp)
            joined = "\n".join(errors)

            self.assertIn("[py38-syntax] orca_lite/bad_py.py", joined)
            self.assertIn("[stdlib-only] orca_lite/bad_import.py:1", joined)
            self.assertIn("[no-comments] orca_lite/bad_import.py:2", joined)
            self.assertIn("[no-comments] orca_lite/bad_import.py:3", joined)
            self.assertIn("[no-comments] static/styles.css:2", joined)
            self.assertIn("[no-comments] static/app.js:16", joined)
            self.assertIn("[no-backdrop-filter] static/styles.css:3", joined)
            self.assertIn("[offline-only] static/app.js:15", joined)
            self.assertIn("[no-native-dialog] static/app.js:17", joined)
            self.assertIn("[no-native-dialog] static/app.js:18", joined)
            self.assertIn("[no-native-dialog] static/app.js:19", joined)
            self.assertIn("[css-var] static/styles.css:3: undefined CSS variable '--danger'", joined)
            self.assertIn("[dom-id] static/app.js:14: element id 'ghost-el'", joined)

            self.assertNotIn("vendor", joined)
            self.assertNotIn("--dyn", joined)
            self.assertNotIn("--ok", joined)
            self.assertNotIn("real-el", joined)
            self.assertNotIn("icons.svg", joined)
            for ok_line in range(1, 12):
                self.assertNotIn(f"static/app.js:{ok_line}:", joined)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_check_js_syntax_uses_es_module_mode(self) -> None:
        checker = _load_check_module()
        tmp = Path(tempfile.mkdtemp(prefix="orca_hygiene_node_"))
        try:
            (tmp / "static").mkdir()
            (tmp / "static" / "mod.js").write_text("export const x = 1;\n", encoding="utf-8")
            calls: List[Any] = []

            def fake_run(cmd: Any, **kwargs: Any) -> Any:
                calls.append((cmd, kwargs.get("input")))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(checker.shutil, "which", return_value="/usr/local/bin/node"):
                with mock.patch.object(checker.subprocess, "run", side_effect=fake_run):
                    errors = checker.check_js_syntax(tmp)
            self.assertEqual(errors, [])
            self.assertEqual(
                calls,
                [(["/usr/local/bin/node", "--input-type=module", "--check"], "export const x = 1;\n")],
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_structural_guards_css_split_imports_assets_and_budgets(self) -> None:
        checker = _load_check_module()
        tmp = Path(tempfile.mkdtemp(prefix="orca_hygiene_struct_"))
        try:
            (tmp / "orca_lite" / "chat").mkdir(parents=True)
            (tmp / "static" / "css").mkdir(parents=True)

            (tmp / "orca_lite" / "__init__.py").write_text("from __future__ import annotations\n", encoding="utf-8")
            (tmp / "orca_lite" / "models.py").write_text(
                "from __future__ import annotations\nfrom . import store\n",
                encoding="utf-8",
            )
            (tmp / "orca_lite" / "store.py").write_text(
                "from __future__ import annotations\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import server\n",
                encoding="utf-8",
            )
            (tmp / "orca_lite" / "server.py").write_text(
                "from __future__ import annotations\nfrom . import store\n",
                encoding="utf-8",
            )
            (tmp / "orca_lite" / "chat" / "__init__.py").write_text("from __future__ import annotations\n", encoding="utf-8")
            (tmp / "orca_lite" / "chat" / "a.py").write_text(
                "from __future__ import annotations\nfrom . import b\n",
                encoding="utf-8",
            )
            (tmp / "orca_lite" / "chat" / "b.py").write_text(
                "from __future__ import annotations\nfrom . import a\n",
                encoding="utf-8",
            )
            (tmp / "orca_lite" / "chat" / "big.py").write_text("x = 1\n" * 1205, encoding="utf-8")

            (tmp / "static" / "index.html").write_text(
                '<!doctype html><html><head>'
                '<link rel="stylesheet" href="./css/base.css" />'
                '<link rel="stylesheet" href="./css/chat.css" />'
                '<link rel="stylesheet" href="./css/missing.css" />'
                '</head><body><script type="module" src="./app.js"></script></body></html>\n',
                encoding="utf-8",
            )
            (tmp / "static" / "css" / "base.css").write_text(
                ":root { --shared-bg: #111; --orphan-tok: #222; }\n",
                encoding="utf-8",
            )
            (tmp / "static" / "css" / "chat.css").write_text(
                ".pane { background: var(--shared-bg); color: var(--missing-tok); }\n",
                encoding="utf-8",
            )
            (tmp / "static" / "app.js").write_text(
                'import { foo } from "./sub.js";\nconsole.log(foo);\n',
                encoding="utf-8",
            )
            (tmp / "static" / "sub.js").write_text(
                'import "./app.js";\nimport { nope } from "./ghost.js";\nexport const foo = nope;\n',
                encoding="utf-8",
            )

            errors = checker.run_checks(tmp)
            joined = "\n".join(errors)

            self.assertIn("[css-var] static/css/chat.css:1: undefined CSS variable '--missing-tok'", joined)
            self.assertIn("[css-var-unused] static/css/base.css: unused CSS variable '--orphan-tok'", joined)
            self.assertNotIn("--shared-bg", joined)
            self.assertIn("[static-ref] static/index.html:1: missing static asset './css/missing.css'", joined)
            self.assertIn("[static-ref] static/sub.js:2: missing JS import './ghost.js'", joined)
            self.assertIn("[import-boundary] orca_lite/models.py:2", joined)
            self.assertIn("[import-cycle] orca_lite.chat.a -> orca_lite.chat.b -> orca_lite.chat.a", joined)
            self.assertNotIn("orca_lite/store.py", joined)
            self.assertIn("[import-boundary] static/sub.js:1", joined)
            self.assertIn("[import-cycle] static/app.js -> static/sub.js -> static/app.js", joined)
            self.assertIn("[file-size] orca_lite/chat/big.py: 1205 lines exceeds budget of 1200", joined)

            (tmp / "SKILL.md").write_text(
                "cd /Users/alice/dev/orca-lite\n"
                "export PATH=/home/bob/bin:$PATH\n"
                "open /mnt/c/Users/wt/repo\n"
                "dir C:\\Users\\wt\\dev\n",
                encoding="utf-8",
            )
            path_errors = "\n".join(checker.check_no_hardcoded_paths(tmp))
            self.assertIn("[hardcoded-path] SKILL.md:1: disallowed machine-specific path '/Users/alice'", path_errors)
            self.assertIn("[hardcoded-path] SKILL.md:2: disallowed machine-specific path '/home/bob'", path_errors)
            self.assertIn("[hardcoded-path] SKILL.md:3: disallowed machine-specific path '/mnt/c/Users'", path_errors)
            self.assertIn("[hardcoded-path] SKILL.md:4: disallowed machine-specific path 'C:\\Users\\wt'", path_errors)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

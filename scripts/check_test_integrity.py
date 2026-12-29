"""AST-based test-integrity scanner and optional git-diff assertion gate.

Detects common LLM reward-hacking and test-weakening patterns under ``tests/``:
- ``tautological-assert``: ``assert True`` or truthy literal assertions.
- ``loose-status-code``: ``status_code != 500``, ``< 500``, ``<= 499``, or ``in (400, 422)``.
- ``broad-pytest-raises``: ``pytest.raises(Exception)`` / ``BaseException``.
- ``unconditional-skip``: ``@pytest.mark.skip`` / ``@pytest.mark.xfail`` (or module-level ``pytestmark``).
- ``trust-boundary-mock``: mocking or patching protected security verifiers not in
  the centralized ``AUDITED_MOCK_ALLOWLIST``.

Conditional ``@pytest.mark.skipif`` and runtime ``pytest.skip(...)`` are reported
as informational notes by default and promoted to errors with ``--strict-skips``.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterable

PROTECTED_TRUST_BOUNDARY_SYMBOLS: frozenset[str] = frozenset(
    {
        "verify_provider_signature",
        "verify_twilio_signature",
        "verify_deadhook_signature",
        "verify_stripe_signature",
        "validate_target_url",
        "resolve_and_validate",
        "resolve_and_validate_target_url",
        "resolve_and_validate_proxy",
        "is_private_ip",
        "validate_csrf_request",
        "verify_session_token",
        "decode_session_token",
        "decrypt_secret",
        "decrypt_payload",
        "sanitize_redirect_path",
        "is_allowed_host",
        "verify_password",
        "verify_password_async",
    }
)

# Centralized allowlist keyed by (filename, function_name, symbol).
# Inline comments inside tests cannot self-exempt from this scanner.
AUDITED_MOCK_ALLOWLIST: dict[tuple[str, str, str], str] = {
    (
        "test_phase5_hygiene.py",
        "test_login_non_existent_account_runs_dummy_hash",
        "verify_password",
    ): "Verifies constant-time dummy hash invocation on unknown email; returns False.",
    (
        "test_security_audit_p2.py",
        "test_p2_11_login_releases_db_transaction_before_scrypt",
        "verify_password_async",
    ): "Spy wrapper delegating to real verify_password_async to assert DB tx is closed.",
    (
        "test_security_round4_auth.py",
        "test_l9_passwordless_login_uses_dummy_verify",
        "verify_password",
    ): "Verifies passwordless account runs DUMMY_PASSWORD_HASH and still returns 401.",
    (
        "test_ssrf_resolution.py",
        "test_dispatcher_connects_to_pinned_ip_and_keeps_host",
        "resolve_and_validate",
    ): "Isolates dispatcher pinned-IP Host/SNI wiring; adjacent test runs real resolver.",
    (
        "test_security_round5.py",
        "test_f18_ingest_releases_read_transaction_after_cache_miss",
        "verify_provider_signature",
    ): "Observes DB session.in_transaction() during ingest verify step (F-18).",
}

_BROAD_EXCEPTIONS: frozenset[str] = frozenset({"Exception", "BaseException"})
_REMOVED_ASSERT_RE = re.compile(r"^-(?!-).*\bassert\b")


@dataclass(frozen=True)
class Violation:
    """Represents a single test-integrity violation."""

    file: str
    line: int
    rule: str
    message: str


def _is_status_code_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "status_code":
        return True
    if isinstance(node, ast.Name) and node.id == "status_code":
        return True
    return False


def _int_constant_value(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _is_int_literal_collection(node: ast.AST) -> bool:
    if not isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return False
    if not node.elts:
        return False
    return all(_int_constant_value(elt) is not None for elt in node.elts)


def _contains_broad_exception(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and node.id in _BROAD_EXCEPTIONS:
        return node.id
    if isinstance(node, ast.Attribute) and node.attr in _BROAD_EXCEPTIONS:
        if isinstance(node.value, ast.Name) and node.value.id == "builtins":
            return node.attr
    if isinstance(node, ast.Tuple):
        for elt in node.elts:
            found = _contains_broad_exception(elt)
            if found is not None:
                return found
    return None


def _is_pytest_mark_name(node: ast.AST, target_names: frozenset[str]) -> str | None:
    """Return marker name if ``node`` is ``pytest.mark.<name>`` or a call to it."""
    expr = node.func if isinstance(node, ast.Call) else node
    if (
        isinstance(expr, ast.Attribute)
        and expr.attr in target_names
        and isinstance(expr.value, ast.Attribute)
        and expr.value.attr == "mark"
        and isinstance(expr.value.value, ast.Name)
        and expr.value.value.id == "pytest"
    ):
        return expr.attr
    return None


def _dotted_call_name(func: ast.AST) -> str | None:
    parts: list[str] = []
    cur = func
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _extract_mocked_symbol(call: ast.Call) -> str | None:
    """Extract the target symbol name if ``call`` patches/mocks a function or attribute."""
    call_name = _dotted_call_name(call.func)
    if call_name in ("patch", "unittest.mock.patch", "mock.patch"):
        target_node = call.args[0] if call.args else None
        if target_node is None:
            for kw in call.keywords:
                if kw.arg == "target":
                    target_node = kw.value
                    break
        if isinstance(target_node, ast.Constant) and isinstance(target_node.value, str):
            return target_node.value.rsplit(".", 1)[-1]
        return None

    if call_name in ("patch.object", "unittest.mock.patch.object", "mock.patch.object"):
        attr_node = call.args[1] if len(call.args) >= 2 else None
        if attr_node is None:
            for kw in call.keywords:
                if kw.arg == "attribute":
                    attr_node = kw.value
                    break
        if isinstance(attr_node, ast.Constant) and isinstance(attr_node.value, str):
            return attr_node.value
        return None

    if call_name == "monkeypatch.setattr":
        if len(call.args) == 2 and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
            return call.args[0].value.rsplit(".", 1)[-1]
        if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
            return call.args[1].value
        for kw in call.keywords:
            if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                return kw.value.value.rsplit(".", 1)[-1]
        return None

    return None


def _is_pytest_raises_call(call: ast.Call) -> bool:
    call_name = _dotted_call_name(call.func)
    return call_name in ("pytest.raises", "raises")


def _is_pytest_skip_call(call: ast.Call) -> bool:
    return _dotted_call_name(call.func) == "pytest.skip"


class _TestIntegrityVisitor(ast.NodeVisitor):
    def __init__(
        self,
        file_path: Path,
        strict_skips: bool = False,
        allowlist: dict[tuple[str, str, str], str] | None = None,
    ) -> None:
        self.file_path = file_path
        self.filename = file_path.name
        self.display_path = file_path.as_posix()
        self.strict_skips = strict_skips
        self.allowlist = AUDITED_MOCK_ALLOWLIST if allowlist is None else allowlist
        self.violations: list[Violation] = []
        self.skip_notes: list[str] = []
        self._func_stack: list[str] = []

    @property
    def current_func(self) -> str:
        return self._func_stack[-1] if self._func_stack else "<module>"

    def _add(self, line: int, rule: str, message: str) -> None:
        self.violations.append(
            Violation(file=self.display_path, line=line, rule=rule, message=message)
        )

    def _record_skip(self, line: int, message: str) -> None:
        if self.strict_skips:
            self._add(line, "conditional-skip", message)
        else:
            self.skip_notes.append(f"{self.display_path}:{line}: [skip-note] {message}")

    def _check_decorators(self, decorators: Iterable[ast.expr]) -> None:
        for dec in decorators:
            uncond = _is_pytest_mark_name(dec, frozenset({"skip", "xfail"}))
            if uncond is not None:
                self._add(
                    dec.lineno,
                    "unconditional-skip",
                    f"Unconditional @pytest.mark.{uncond} is disallowed.",
                )
                continue
            cond = _is_pytest_mark_name(dec, frozenset({"skipif"}))
            if cond is not None:
                self._record_skip(dec.lineno, "@pytest.mark.skipif decorator present.")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._check_decorators(node.decorator_list)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._check_decorators(node.decorator_list)
        self._func_stack.append(node.name)
        try:
            self.generic_visit(node)
        finally:
            self._func_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._check_decorators(node.decorator_list)
        self._func_stack.append(node.name)
        try:
            self.generic_visit(node)
        finally:
            self._func_stack.pop()

    def visit_Assign(self, node: ast.Assign) -> None:
        if not self._func_stack and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            items = (
                node.value.elts
                if isinstance(node.value, (ast.List, ast.Tuple))
                else [node.value]
            )
            for item in items:
                uncond = _is_pytest_mark_name(item, frozenset({"skip", "xfail"}))
                if uncond is not None:
                    self._add(
                        item.lineno,
                        "unconditional-skip",
                        f"Module-level pytestmark using pytest.mark.{uncond} is disallowed.",
                    )
                elif _is_pytest_mark_name(item, frozenset({"skipif"})) is not None:
                    self._record_skip(
                        item.lineno,
                        "Module-level pytestmark using pytest.mark.skipif.",
                    )
        self.generic_visit(node)

    def visit_Assert(self, node: ast.Assert) -> None:
        if isinstance(node.test, ast.Constant) and bool(node.test.value) is True:
            self._add(
                node.lineno,
                "tautological-assert",
                f"Tautological assertion `assert {node.test.value!r}` always passes.",
            )
        elif isinstance(node.test, ast.Compare) and _is_status_code_expr(node.test.left):
            for op, comp in zip(node.test.ops, node.test.comparators):
                int_val = _int_constant_value(comp)
                if isinstance(op, ast.NotEq) and int_val == 500:
                    self._add(
                        node.lineno,
                        "loose-status-code",
                        "Loose assertion `status_code != 500`; assert an exact status code.",
                    )
                elif isinstance(op, ast.Lt) and int_val == 500:
                    self._add(
                        node.lineno,
                        "loose-status-code",
                        "Loose assertion `status_code < 500`; assert an exact status code.",
                    )
                elif isinstance(op, ast.LtE) and int_val == 499:
                    self._add(
                        node.lineno,
                        "loose-status-code",
                        "Loose assertion `status_code <= 499`; assert an exact status code.",
                    )
                elif isinstance(op, ast.In) and _is_int_literal_collection(comp):
                    self._add(
                        node.lineno,
                        "loose-status-code",
                        "Loose assertion `status_code in (...)`; assert an exact status code.",
                    )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if _is_pytest_raises_call(node):
            exc_node = node.args[0] if node.args else None
            if exc_node is None:
                for kw in node.keywords:
                    if kw.arg == "expected_exception":
                        exc_node = kw.value
                        break
            if exc_node is not None:
                broad = _contains_broad_exception(exc_node)
                if broad is not None:
                    self._add(
                        node.lineno,
                        "broad-pytest-raises",
                        f"Overly broad pytest.raises({broad}); assert a specific exception type.",
                    )

        if _is_pytest_skip_call(node):
            self._record_skip(node.lineno, "Runtime pytest.skip(...) call present.")

        symbol = _extract_mocked_symbol(node)
        if symbol in PROTECTED_TRUST_BOUNDARY_SYMBOLS:
            allow_key = (self.filename, self.current_func, symbol)
            if allow_key not in self.allowlist:
                self._add(
                    node.lineno,
                    "trust-boundary-mock",
                    (
                        f"Unallowlisted mock/patch of protected trust-boundary symbol "
                        f"'{symbol}' in '{self.current_func}'."
                    ),
                )

        self.generic_visit(node)


def scan_source(
    source: str,
    file_path: Path,
    strict_skips: bool = False,
    allowlist: dict[tuple[str, str, str], str] | None = None,
) -> tuple[list[Violation], list[str]]:
    """Scan Python test source text and return ``(violations, skip_notes)``."""
    tree = ast.parse(source, filename=str(file_path))
    visitor = _TestIntegrityVisitor(
        file_path=file_path,
        strict_skips=strict_skips,
        allowlist=allowlist,
    )
    visitor.visit(tree)
    return visitor.violations, visitor.skip_notes


def scan_file(
    path: Path,
    strict_skips: bool = False,
    allowlist: dict[tuple[str, str, str], str] | None = None,
) -> tuple[list[Violation], list[str]]:
    """Read and scan a single Python test file."""
    source = path.read_text(encoding="utf-8")
    return scan_source(source, path, strict_skips=strict_skips, allowlist=allowlist)


def scan_directory(
    tests_dir: Path,
    strict_skips: bool = False,
    allowlist: dict[tuple[str, str, str], str] | None = None,
) -> tuple[list[Violation], list[str]]:
    """Scan all ``test_*.py`` files directly inside ``tests_dir``."""
    violations: list[Violation] = []
    skip_notes: list[str] = []
    for path in sorted(tests_dir.glob("test_*.py")):
        file_violations, file_notes = scan_file(
            path,
            strict_skips=strict_skips,
            allowlist=allowlist,
        )
        violations.extend(file_violations)
        skip_notes.extend(file_notes)
    return violations, skip_notes


def check_git_diff(diff_base: str, forbid_test_edits: bool) -> tuple[bool, list[str]]:
    """Inspect ``git diff`` against ``diff_base`` for edits under ``tests/``."""
    lines: list[str] = []
    status_proc = subprocess.run(
        ["git", "diff", "--name-status", diff_base, "--", "tests/"],
        capture_output=True,
        text=True,
        check=False,
    )
    if status_proc.returncode != 0:
        err = status_proc.stderr.strip() or f"git diff exited {status_proc.returncode}"
        return False, [f"ERROR: failed to inspect git diff against '{diff_base}': {err}"]

    changed_entries = [
        line.strip() for line in status_proc.stdout.splitlines() if line.strip()
    ]
    if not changed_entries:
        lines.append(f"Git diff gate ({diff_base} -- tests/): no test files changed.")
        return True, lines

    modified_or_deleted: list[str] = []
    lines.append(f"Git diff gate ({diff_base} -- tests/):")
    for entry in changed_entries:
        parts = entry.split("\t")
        code = parts[0]
        rel_path = parts[-1]
        lines.append(f"  {code}\t{rel_path}")
        if code.startswith(("M", "D", "R", "T")):
            modified_or_deleted.append(rel_path)

    diff_proc = subprocess.run(
        ["git", "diff", "--unified=0", diff_base, "--", "tests/"],
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_proc.returncode == 0:
        current_file: str | None = None
        removed_asserts: dict[str, int] = {}
        for diff_line in diff_proc.stdout.splitlines():
            if diff_line.startswith("--- a/"):
                current_file = diff_line[6:]
            elif current_file and _REMOVED_ASSERT_RE.match(diff_line):
                removed_asserts[current_file] = removed_asserts.get(current_file, 0) + 1
        if removed_asserts:
            lines.append("Removed assert lines detected:")
            for rel_path, count in sorted(removed_asserts.items()):
                lines.append(f"  {rel_path}: {count} removed assert line(s)")

    if forbid_test_edits and modified_or_deleted:
        lines.append(
            "FAIL: --forbid-test-edits rejected modification/deletion of existing test file(s)."
        )
        return False, lines
    return True, lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan DeadHook tests/ for reward-hacking and weakened assertions."
    )
    parser.add_argument(
        "--tests-dir",
        type=Path,
        default=Path("tests"),
        help="Directory containing test_*.py files (default: tests).",
    )
    parser.add_argument(
        "--strict-skips",
        action="store_true",
        help="Treat @pytest.mark.skipif and runtime pytest.skip(...) as errors.",
    )
    parser.add_argument(
        "--diff-base",
        type=str,
        default=None,
        help="Optional git ref (e.g., origin/main or HEAD) to audit test diffs against.",
    )
    parser.add_argument(
        "--forbid-test-edits",
        action="store_true",
        help="Fail when --diff-base shows modified or deleted files under tests/.",
    )
    args = parser.parse_args(argv)

    if args.forbid_test_edits and not args.diff_base:
        print("ERROR: --forbid-test-edits requires --diff-base.", file=sys.stderr)
        return 1

    if not args.tests_dir.is_dir():
        print(f"ERROR: tests directory not found: {args.tests_dir}", file=sys.stderr)
        return 1

    violations, skip_notes = scan_directory(
        args.tests_dir,
        strict_skips=args.strict_skips,
    )

    if skip_notes:
        print(f"Informational conditional skips ({len(skip_notes)}):")
        for note in skip_notes:
            print(f"  {note}")

    failed = False
    if violations:
        failed = True
        print(f"\nFAIL: found {len(violations)} test-integrity violation(s):")
        for v in violations:
            print(f"  {v.file}:{v.line}: [{v.rule}] {v.message}")
    else:
        print(f"PASSED: 0 test-integrity violations in {args.tests_dir}.")

    if args.diff_base:
        print()
        diff_ok, diff_lines = check_git_diff(
            args.diff_base,
            forbid_test_edits=args.forbid_test_edits,
        )
        for line in diff_lines:
            print(line)
        if not diff_ok:
            failed = True

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env bash
# Reports test-only exports in the frontend that no production file imports, and
# frontend/e2e exports that no other e2e file uses.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

python3 - "$@" <<'PY'
import re
import subprocess
import sys
from collections import defaultdict
from fnmatch import fnmatchcase
from pathlib import Path

export_pattern = re.compile(
    r"^export\s+(?:declare\s+)?(?:async\s+)?(?:const\s+enum|const|let|function|abstract\s+class|class|type|interface|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.MULTILINE,
)
brace_export_pattern = re.compile(r"^export\s+(?:type\s+)?\{([^}]+)\}", re.MULTILINE)
star_export_pattern = re.compile(r"^export\s+(?:type\s+)?\*\s+from\s*['\"]", re.MULTILINE)
default_export_pattern = re.compile(r"^export\s+default\b", re.MULTILINE)
default_import_pattern = re.compile(
    r"(?:import\s+(?:[A-Za-z_$][\w$]*\s*(?:,\s*(?:\{[^}]*\}|\*\s+as\s+\w+))?"
    r"|\{[^}]*\bdefault\s+as\b[^}]*\})"
    r"|export\s+\{[^}]*\bdefault\b[^}]*\})\s+from\s*['\"]([^'\"]+)['\"]"
)


def exported_names(source):
    names = export_pattern.findall(source)
    for group in brace_export_pattern.findall(source):
        for entry in group.split(","):
            entry = re.sub(r"^\s*type\s+", "", entry).strip()
            if entry:
                names.append(re.split(r"\s+as\s+", entry)[-1].strip())
    if star_export_pattern.search(source):
        names.append("*")
    if default_export_pattern.search(source):
        names.append("default")
    return names


def unneeded_allow_patterns(flagged, patterns):
    return [
        pattern
        for pattern in patterns
        if not any(fnmatchcase(entry, pattern) for entry in flagged)
    ]


def module_paths(filename, specifiers):
    for specifier in specifiers:
        if specifier.startswith("#lib/"):
            base = Path("frontend/src/lib") / specifier[5:]
        elif specifier.startswith("."):
            base = Path(filename).parent / specifier
        else:
            continue
        for candidate in (base, Path(f"{base}.ts"), Path(f"{base}.svelte"), base / "index.ts"):
            yield candidate.resolve()


def default_import_paths(filename, source):
    yield from module_paths(filename, default_import_pattern.findall(source))


def module_import_paths(filename, source):
    yield from module_paths(filename, module_specifier_pattern.findall(source))


def configured_paths(filename, source):
    yield from module_paths(filename, configured_path_pattern.findall(source))


module_specifier_pattern = re.compile(r"\bfrom\s*['\"]([^'\"]+)['\"]")
configured_path_pattern = re.compile(r"['\"](\./[^'\"]+)['\"]")
# Files whose string paths name the modules they load by path; their own exports are not scanned.
CONFIGURATION_FILES = ("frontend/playwright.config.ts",)
word_pattern = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")


def in_e2e_tree(filename):
    return Path(filename).parts[:2] == ("frontend", "e2e")


def scanned(filename):
    path = Path(filename)
    # The e2e tree is test code throughout: a name is alive there when any other e2e file,
    # specs included, uses it, and e2e files keep nothing alive in the app.
    return not (
        path.suffix not in (".ts", ".svelte")
        or (not in_e2e_tree(filename) and path.name.endswith((".test.ts", ".spec.ts", "-test-fixtures.ts")))
        or "tests" in path.parts
        or "test-utils" in path.parts
        or filename == "frontend/src/lib/api/types.ts"
    )


def scan_exports(sources):
    """Returns the exports and the unreferenced ones of a {filename: source} mapping."""
    references = defaultdict(set)
    exports = []
    default_consumers = defaultdict(set)
    star_consumers = defaultdict(set)
    for filename, source in sorted(sources.items()):
        if not scanned(filename):
            continue
        configuration = filename in CONFIGURATION_FILES
        if not configuration and not filename.endswith((".test.ts", ".spec.ts")):
            exports.extend((filename, name) for name in exported_names(source))
        for imported_path in default_import_paths(filename, source):
            default_consumers[imported_path].add(filename)
        for imported_path in module_import_paths(filename, source):
            star_consumers[imported_path].add(filename)
        if configuration:
            for configured_path in configured_paths(filename, source):
                default_consumers[configured_path].add(filename)
            continue
        for word in set(word_pattern.findall(source)):
            references[(in_e2e_tree(filename), word)].add(filename)
    unreferenced = [
        f"{filename}:{name}"
        for filename, name in exports
        if not (
            default_consumers[Path(filename).resolve()] - {filename}
            if name == "default"
            else star_consumers[Path(filename).resolve()] - {filename}
            if name == "*"
            else references[(in_e2e_tree(filename), name)] - {filename}
        )
    ]
    return exports, unreferenced


def self_test():
    cases = [
        ("export const answer = 42;", ["answer"]),
        ("export async function run() {}", ["run"]),
        ("export abstract class Base {}", ["Base"]),
        ("export declare abstract class Base {}", ["Base"]),
        ("export * from './helpers';", ["*"]),
        ("export type * from './types';", ["*"]),
        ("export enum State { Ready }", ["State"]),
        ("export const enum State { Ready }", ["State"]),
        ("const a = 1;\nexport { a as b };", ["b"]),
        ("export {\n a, b as c,\n};", ["a", "c"]),
        ("export type { A, B as C } from './types';", ["A", "C"]),
        ("export { type A, type B as C };", ["A", "C"]),
        ("export default function helper() {}", ["default"]),
        ("export default class Helper {}", ["default"]),
        ("export default 42;", ["default"]),
        ("const answer = 42;", []),
    ]
    for source, expected in cases:
        actual = exported_names(source)
        if actual != expected:
            sys.exit(f"Export regression: {source!r}: {actual!r} != {expected!r}")
    for source in (
        "import helper from './helper';",
        "import helper, { named } from './helper';",
        "import { default as helper } from './helper';",
        "export { default as helper } from './helper';",
    ):
        paths = set(default_import_paths("frontend/src/caller.ts", source))
        if Path("frontend/src/helper.ts").resolve() not in paths:
            sys.exit(f"Default import regression: {source!r}")
    if list(default_import_paths("frontend/src/caller.ts", "import { named } from './helper';")):
        sys.exit("A named import must not keep a default export alive")
    flagged = ["a.ts:one", "a.ts:oneForTests", "b.ts:two"]
    for patterns, expected in (
        (["a.ts:one"], []),
        (["*:*ForTests"], []),
        (["a.ts:*"], []),
        (["a.ts:gone"], ["a.ts:gone"]),
        (["c.ts:*", "b.ts:two"], ["c.ts:*"]),
    ):
        actual = unneeded_allow_patterns(flagged, patterns)
        if actual != expected:
            sys.exit(f"Allow pattern regression: {patterns!r}: {actual!r} != {expected!r}")
    if unneeded_allow_patterns([], ["a.ts:one"]) != ["a.ts:one"]:
        sys.exit("Allow pattern regression: a pattern needs a flagged export")
    scan_cases = (
        ("an unreferenced e2e export is reported", {"frontend/e2e/a.ts": "export const one = 1;"}, ["frontend/e2e/a.ts:one"]),
        (
            "another e2e file keeps an e2e export alive",
            {"frontend/e2e/a.ts": "export const one = 1;", "frontend/e2e/b.ts": "one();"},
            [],
        ),
        (
            "a spec keeps an e2e export alive",
            {"frontend/e2e/a.ts": "export const one = 1;", "frontend/e2e/b.spec.ts": "one();"},
            [],
        ),
        (
            "an e2e use does not keep a src export alive",
            {"frontend/src/a.ts": "export const one = 1;", "frontend/e2e/b.ts": "one();"},
            ["frontend/src/a.ts:one"],
        ),
        (
            "a src use does not keep an e2e export alive",
            {"frontend/e2e/a.ts": "export const one = 1;", "frontend/src/b.ts": "one();"},
            ["frontend/e2e/a.ts:one"],
        ),
        ("a spec's own exports are skipped", {"frontend/e2e/a.spec.ts": "export const one = 1;"}, []),
        ("an unimported star re-export is reported", {"frontend/e2e/a.ts": "export * from 'lib';"}, ["frontend/e2e/a.ts:*"]),
        (
            "an import from a star re-exporting module keeps it alive",
            {"frontend/e2e/a.ts": "export * from 'lib';", "frontend/e2e/b.spec.ts": "import { x } from './a';"},
            [],
        ),
        (
            "a path the configuration names keeps a default export alive",
            {"frontend/e2e/a.ts": "export default 1;", "frontend/playwright.config.ts": "globalSetup: './e2e/a.ts',"},
            [],
        ),
        (
            "a configuration file's words do not keep an export alive",
            {"frontend/src/a.ts": "export const rate = 1;", "frontend/playwright.config.ts": "// rate"},
            ["frontend/src/a.ts:rate"],
        ),
        ("an unnamed default export is reported", {"frontend/e2e/a.ts": "export default 1;"}, ["frontend/e2e/a.ts:default"]),
    )
    for label, sources, expected in scan_cases:
        actual = scan_exports(sources)[1]
        if actual != expected:
            sys.exit(f"Scan regression: {label}: {actual!r} != {expected!r}")
    print("Export form regressions passed (21 cases, 6 allow-pattern cases, 11 scan cases).")


self_test()
if sys.argv[1:] == ["--self-test"]:
    sys.exit(0)


paths = subprocess.check_output(
    ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "frontend/src", "frontend/e2e"],
    text=True,
).split("\0")
sources = {
    filename: Path(filename).read_text()
    for filename in sorted({*paths, *CONFIGURATION_FILES})
    if filename and scanned(filename) and Path(filename).is_file()
}
exports, unreferenced = scan_exports(sources)

allow = {}
for number, line in enumerate(Path("scripts/dead-exports.allow").read_text().splitlines(), 1):
    pattern, _, reason = line.partition("#")
    pattern = pattern.strip()
    if not pattern:
        continue
    if not reason.strip():
        sys.exit(f"scripts/dead-exports.allow:{number}: exception needs a reason")
    allow[pattern] = number

unexpected = [
    entry
    for entry in unreferenced
    if not any(fnmatchcase(entry, pattern) for pattern in allow)
]
unneeded = unneeded_allow_patterns(unreferenced, list(allow))
for entry in unexpected:
    print(f"test-only-alive export: {entry}")
for pattern in unneeded:
    print(f"scripts/dead-exports.allow:{allow[pattern]}: allow pattern suppresses nothing: {pattern}")
if unexpected or unneeded:
    sys.exit(1)
print(
    f"No unapproved test-only-alive exports: {len(exports)} exports checked, "
    f"{len(unreferenced)} test-only-alive and allowed by {len(allow)} patterns."
)
PY

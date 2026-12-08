import ast
import io
import json
import re
import subprocess
import sys
import tokenize
from collections import Counter
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path
from urllib.parse import unquote, urlsplit

CORE = frozenset({"domain", "evaluator", "ledger", "risk", "serialization"})
APPLICATIONS = (
    "drift.manager",
    "drift.prospective",
    "drift.historical",
    "drift.research",
)
RETIRED = (
    "drift.adapters",
    "drift.agent.gemini_agent",
    "drift.canary",
    "drift.execution",
    "drift.shadow",
)
PROVIDER_IO = ("httpx", "openai", "requests", "socket", "urllib.request")
JAVASCRIPT_SUFFIXES = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}
YAML_SUFFIXES = {".yaml", ".yml"}
INVARIANT = re.compile(
    r"INVARIANT: (tests/[\w/.-]+\.py::test_\w+|https://[^\s]+) - \S.*"
)
LINK = re.compile(r"\]\(\s*(?:<([^>\n]+)>|([^\s()]+))(?:\s+\"[^\"]*\")?\s*\)")


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(("git", *args), cwd=root, text=True)


def paths(root: Path, *args: str) -> list[Path]:
    return [Path(name) for name in git(root, *args, "-z").split("\0") if name]


def yaml_comments(source: str) -> Iterator[tuple[int, str]]:
    output = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "pygments",
            "-l",
            "yaml",
            "-f",
            "raw",
            "-O",
            "stripnl=False,ensurenl=False",
        ],
        input=source,
        text=True,
    )
    line = 1
    for token in output.splitlines():
        kind, _, encoded = token.partition("\t")
        content = str(ast.literal_eval(encoded))
        if kind.startswith("Token.Comment"):
            yield line, content.rstrip("\r\n")
        line += content.count("\n")


def shell_comments(
    path: Path, source: str, *, validate_syntax: bool
) -> Iterator[tuple[int, str]]:
    language = "posix" if path == Path("scripts/verify") else "bash"
    result = subprocess.run(
        [
            str(Path(sys.executable).with_name("shfmt")),
            "-ln",
            language,
            "--filename",
            path.as_posix(),
            "--to-json",
        ],
        input=source,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        if validate_syntax:
            raise ValueError(result.stderr.strip())
        return
    nodes: list[object] = [json.loads(result.stdout)]
    while nodes:
        node = nodes.pop()
        if isinstance(node, dict):
            position, text = node.get("Hash"), node.get("Text")
            if isinstance(position, dict) and isinstance(text, str):
                yield int(position["Line"]), f"#{text}"
            nodes.extend(reversed(node.values()))
        elif isinstance(node, list):
            nodes.extend(reversed(node))


def source_comments(
    path: Path,
    source: str,
    javascript_environment: Path | None,
    *,
    validate_syntax: bool = True,
) -> Iterator[tuple[int, str]]:
    if path.suffix == ".py":
        try:
            for token in tokenize.generate_tokens(io.StringIO(source).readline):
                if token.type == tokenize.COMMENT:
                    yield token.start[0], token.string
        except tokenize.TokenError as error:
            message, (line, _) = error.args
            raise ValueError(f"{path}:{line}: {message}") from error
        except IndentationError as error:
            raise ValueError(f"{path}:{error.lineno}: {error.msg}") from error
    elif path.suffix in JAVASCRIPT_SUFFIXES:
        if javascript_environment is not None:
            output = subprocess.check_output(
                [
                    "node",
                    str(Path(__file__).with_name("verify_javascript.mjs")),
                    str(path),
                ],
                input=source,
                cwd=javascript_environment,
                text=True,
            )
            parsed = json.loads(output)
            if parsed["diagnostics"] and validate_syntax:
                raise ValueError(f"{path}:{parsed['diagnostics'][0]}")
            for line, comment in parsed["comments"]:
                yield int(line), str(comment)
    elif path.suffix in YAML_SUFFIXES:
        yield from yaml_comments(source)
    elif path.suffix == ".sh" or path == Path("scripts/verify"):
        yield from shell_comments(path, source, validate_syntax=validate_syntax)


def valid_invariant(root: Path, comment: str) -> bool:
    body = comment.lstrip("#/* ").removesuffix("*/").rstrip()
    match = INVARIANT.fullmatch(body)
    if match is None or len(body) > 120:
        return False
    anchor = match[1]
    if anchor.startswith("https://"):
        url = urlsplit(anchor)
        return bool(url.hostname and url.path not in ("", "/"))
    filename, _, name = anchor.partition("::")
    target = (root / filename).resolve()
    return (
        target.is_relative_to(root / "tests")
        and target.is_file()
        and any(
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name == name
            for node in ast.walk(ast.parse(target.read_bytes(), filename=filename))
        )
    )


def comment_violations(
    root: Path,
    base: str,
    tracked: list[Path],
    changed: set[Path],
    javascript_environment: Path | None,
) -> Iterator[str]:
    for path in sorted(set(tracked) | changed):
        if not (root / path).is_file() or (
            path.suffix not in {".py", ".sh", *YAML_SUFFIXES, *JAVASCRIPT_SUFFIXES}
            and path != Path("scripts/verify")
        ):
            continue
        source = (root / path).read_text(encoding="utf-8")
        if path not in changed:
            if "INVARIANT:" in source:
                for line, comment in source_comments(
                    path, source, javascript_environment
                ):
                    if "INVARIANT:" in comment and not valid_invariant(root, comment):
                        yield (
                            f"{path}:{line}: INVARIANT must reference a current test "
                            "or external rule"
                        )
            continue
        previous = subprocess.run(
            ["git", "show", f"{base}:{path.as_posix()}"],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
        existing = Counter(
            comment
            for _, comment in source_comments(
                path, previous.stdout, javascript_environment, validate_syntax=False
            )
        )
        for line, comment in source_comments(path, source, javascript_environment):
            if line == 1 and comment.startswith("#!"):
                continue
            if existing[comment] and "INVARIANT:" not in comment:
                existing[comment] -= 1
                continue
            if not valid_invariant(root, comment):
                yield (
                    f"{path}:{line}: remove the comment or use a short "
                    "INVARIANT: tests/path.py::test_name - reason "
                    "(or link to the external protocol rule)"
                )


def import_targets(node: ast.Import | ast.ImportFrom, package: str) -> Iterator[str]:
    if isinstance(node, ast.Import):
        yield from (alias.name for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if node.level:
            module = resolve_name("." * node.level + module, package)
        for alias in node.names:
            yield f"{module}.{alias.name}"


def import_violations(root: Path) -> Iterator[str]:
    for path in sorted((root / "src/drift").rglob("*.py")):
        relative = path.relative_to(root / "src")
        package = ".".join(relative.parent.parts)
        banned: tuple[str, ...] = RETIRED
        if len(relative.parts) > 2 and relative.parts[1] in CORE:
            banned += APPLICATIONS + PROVIDER_IO
        for node in ast.walk(ast.parse(path.read_bytes(), filename=f"src/{relative}")):
            if not isinstance(node, ast.Import | ast.ImportFrom):
                continue
            try:
                targets = tuple(import_targets(node, package))
            except ImportError as error:
                yield f"src/{relative}:{node.lineno}: {error}"
                continue
            for target in targets:
                if any(
                    target == name or target.startswith(f"{name}.") for name in banned
                ):
                    yield (
                        f"src/{relative}:{node.lineno}: {target} crosses the offline "
                        "dependency boundary. Use a core model or pass supplied data."
                    )


def documentation_violations(
    root: Path, tracked: list[Path], changed: set[Path]
) -> Iterator[str]:
    for path in sorted(set(tracked) | changed):
        if (
            path.suffix not in {".md", ".mdc"}
            or path.parts[0]
            not in {
                "AGENTS.md",
                "README.md",
                "docs",
                ".agents",
                ".claude",
                ".cursor",
            }
            or not (root / path).is_file()
        ):
            continue
        fence = ""
        for number, line in enumerate((root / path).read_text().splitlines(), start=1):
            if path in changed and "\N{EM DASH}" in line:
                yield f"{path}:{number}: replace the em dash with ordinary punctuation"
            marker = line.lstrip()[:3]
            if marker in ("```", "~~~"):
                fence = "" if fence == marker else fence or marker
                continue
            if fence:
                continue
            for match in LINK.finditer(line):
                link = urlsplit(match[1] or match[2])
                if (
                    link.scheme
                    or link.netloc
                    or not link.path
                    or link.path.startswith("/")
                ):
                    continue
                destination = (root / path.parent / unquote(link.path)).resolve()
                if not destination.is_relative_to(root) or not destination.exists():
                    yield f"{path}:{number}: missing repository link target {link.path}"


def changed_paths(root: Path, base: str) -> set[Path]:
    return set(paths(root, "diff", "--name-only", "--no-renames", base)) | set(
        paths(root, "ls-files", "--others", "--exclude-standard")
    )


def needs_javascript_parser(
    root: Path, tracked: list[Path], changed: set[Path]
) -> bool:
    return any(
        path.suffix in JAVASCRIPT_SUFFIXES
        and (root / path).is_file()
        and (
            path in changed or "INVARIANT:" in (root / path).read_text(encoding="utf-8")
        )
        for path in set(tracked) | changed
    )


def check_repository(
    root: Path,
    base: str,
    tracked: list[Path],
    changed: set[Path],
    javascript_environment: Path | None,
) -> dict[str, list[str]]:
    router = (root / "AGENTS.md").read_text(encoding="utf-8").splitlines()
    return {
        "root-router-budget": (
            [f"AGENTS.md has {len(router)} lines. Keep the router under 80 lines."]
            if len(router) >= 80
            else []
        ),
        "comment-ratchet": list(
            comment_violations(root, base, tracked, changed, javascript_environment)
        ),
        "offline-import-boundary": list(import_violations(root)),
        "documentation-targets": list(documentation_violations(root, tracked, changed)),
    }

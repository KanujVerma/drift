import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, Never

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue
from verify_policy import (
    changed_paths,
    check_repository,
    git,
    needs_javascript_parser,
    paths,
)

ROOT = Path(__file__).resolve().parents[1]
VERIFICATION = ROOT / ".verification"
Slug = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*$")]
Text = Annotated[str, Field(min_length=1)]
Module = Literal["manager", "prospective", "historical", "research"]
FIXTURE_ARGUMENT = re.compile(r"[A-Za-z0-9_./-]+")
FIXTURE_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
)


def exact_integer(value: object) -> int:
    if type(value) is not int:
        raise ValueError("expected a JSON integer")
    return value


def unique_keys(entries: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in entries:
        if key in result:
            raise ValueError(f"duplicate feature map key: {key!r}")
        result[key] = value
    return result


def invalid_constant(value: str) -> Never:
    raise ValueError(f"invalid feature map number: {value}")


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Command(Contract):
    id: Slug
    module: Module
    args: Annotated[list[Text], Field(min_length=1)]
    invariant: Text


class Success(Command):
    exit_code: Annotated[Literal[0], BeforeValidator(exact_integer)]
    stdout: Annotated[dict[str, JsonValue], Field(min_length=1)]


class Refusal(Command):
    exit_code: Annotated[Literal[2, 3], BeforeValidator(exact_integer)]
    stderr_contains: Text


class Flow(Contract):
    commands: Annotated[list[Success | Refusal], Field(min_length=1)]
    created: list[Text] = Field(default_factory=list)
    absent: list[Text] = Field(default_factory=list)
    unchanged: list[Text] = Field(default_factory=list)


class FeatureMap(Contract):
    schema_version: Annotated[Literal[1], BeforeValidator(exact_integer)]
    fixture_kind: Literal["synthetic-offline"]
    flows: Annotated[dict[Slug, Flow], Field(min_length=1)]


def compare(expected: JsonValue, actual: JsonValue, key: str = "stdout") -> None:
    if isinstance(expected, dict) and isinstance(actual, dict):
        for name, value in expected.items():
            if name not in actual:
                raise ValueError(f"{key}.{name} is missing")
            compare(value, actual[name], f"{key}.{name}")
    elif isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            raise ValueError(f"{key}: expected {len(expected)} rows, got {len(actual)}")
        for index, (value, observed) in enumerate(zip(expected, actual, strict=True)):
            compare(value, observed, f"{key}[{index}]")
    elif type(expected) is not type(actual) or expected != actual:
        raise ValueError(f"{key}: expected {expected!r}, got {actual!r}")


def state_path(workspace: Path, name: str) -> Path:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"invalid fixture state path {name!r}")
    target = (workspace / path).resolve()
    if target == workspace or not target.is_relative_to(workspace):
        raise ValueError(f"fixture state path escapes the workspace: {name!r}")
    return target


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run_flow(flow_id: str, flow: Flow, scratch: Path) -> dict[str, object]:
    room = scratch / flow_id
    room.mkdir()
    workspace = room / "state"
    fixtures = VERIFICATION / "fixtures" / flow_id
    if fixtures.is_dir():
        shutil.copytree(fixtures, workspace)
    else:
        workspace.mkdir()
    home = room / "home"
    home.mkdir()
    network_log = room / "network.log"
    env = {
        "HOME": str(home),
        "TMPDIR": str(room),
        "XDG_CONFIG_HOME": str(home),
        "XDG_DATA_HOME": str(home),
        "PYTHONPATH": str(ROOT / "scripts" / "verify_offline"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "DRIFT_VERIFY_NETWORK_LOG": str(network_log),
    }
    initial = {name: digest(state_path(workspace, name)) for name in flow.unchanged}
    if any(state_path(workspace, name).exists() for name in flow.created):
        raise ValueError(f"{flow_id}: a declared output is already present in the seed")
    results: list[dict[str, object]] = []
    errors: list[str] = []
    seen: set[str] = set()
    for step in flow.commands:
        if step.id in seen:
            raise ValueError(f"{flow_id}: duplicate command id {step.id}")
        seen.add(step.id)
        command = ["-m", f"drift.{step.module}", *step.args]
        record: dict[str, object] = {
            "id": step.id,
            "invariant": step.invariant,
            "argv": ["python", *command],
        }
        try:
            for argument in step.args:
                value = (
                    argument.split("=", 1)[-1]
                    if argument.startswith("--")
                    else argument
                )
                if not (
                    FIXTURE_ARGUMENT.fullmatch(value)
                    or FIXTURE_TIMESTAMP.fullmatch(value)
                ):
                    raise ValueError(f"unsupported fixture argument {argument!r}")
                state_path(workspace, value)
            results.append(record)
            result = subprocess.run(
                [sys.executable, *command],
                cwd=workspace,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            record.update(
                exit_code=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
            )
            if result.returncode != step.exit_code:
                raise ValueError(
                    f"expected exit {step.exit_code}, got {result.returncode}"
                )
            if isinstance(step, Success):
                compare(step.stdout, json.loads(result.stdout))
            elif step.stderr_contains not in result.stderr or result.stdout:
                raise ValueError(
                    f"expected refusal containing {step.stderr_contains!r}"
                )
        except (OSError, subprocess.TimeoutExpired, ValueError) as error:
            record["error"] = str(error)
            errors.append(f"{step.id}: {error}")
            break
    files: dict[str, object] = {}
    for name in flow.created:
        path = state_path(workspace, name)
        if path.is_file():
            files[name] = {"created_sha256": digest(path)}
        else:
            errors.append(f"expected created file {name}")
    for name in flow.absent:
        if state_path(workspace, name).exists():
            errors.append(f"unexpected file or directory {name}")
        else:
            files[name] = {"absent": True}
    for name, before in initial.items():
        path = state_path(workspace, name)
        if path.is_file() and digest(path) == before:
            files[name] = {"unchanged_sha256": before}
        else:
            errors.append(f"fixture state changed: {name}")
    events = network_log.read_text().splitlines() if network_log.exists() else []
    attempts = [event for event in events if event != "ready"]
    guard_ready = events.count("ready") == len(results)
    if not guard_ready:
        errors.append("offline I/O guard was missing from a subprocess")
    if attempts:
        errors.append(f"external I/O attempted: {', '.join(attempts)}")
    return {
        "status": "failed" if errors else "passed",
        "commands": results,
        "files": files,
        "offline_guard_ready": guard_ready,
        "external_io_attempts": attempts,
        "errors": errors,
    }


def _run_buffered_check(
    name: str, argv: list[str], *, cwd: Path = ROOT
) -> tuple[int, str]:
    completed = subprocess.run(
        argv,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    return completed.returncode, completed.stdout


def _emit_check(name: str, returncode: int, output: str) -> int:
    print(f"Checking {name}", file=sys.stderr, flush=True)
    if output:
        sys.stderr.write(output)
        if not output.endswith("\n"):
            sys.stderr.write("\n")
        sys.stderr.flush()
    return returncode


def local_check(name: str, argv: list[str], *, cwd: Path = ROOT) -> int:
    print(f"Checking {name}", file=sys.stderr, flush=True)
    return subprocess.run(argv, cwd=cwd, stdout=sys.stderr, check=False).returncode


def install_signin(signin: Path) -> int:
    shutil.copytree(
        ROOT / "tools" / "chatgpt-signin",
        signin,
        ignore=shutil.ignore_patterns("node_modules", "dist"),
    )
    return local_check(
        "sign-in dependencies",
        ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
        cwd=signin,
    )


def _install_signin_buffered(signin: Path) -> tuple[int, str]:
    shutil.copytree(
        ROOT / "tools" / "chatgpt-signin",
        signin,
        ignore=shutil.ignore_patterns("node_modules", "dist"),
    )
    return _run_buffered_check(
        "sign-in dependencies",
        ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
        cwd=signin,
    )


def _run_parallel_checks(
    specs: list[tuple[str, str, list[str], Path]],
) -> dict[str, int]:
    results: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=len(specs)) as executor:
        futures: list[tuple[str, str, Future[tuple[int, str]]]] = [
            (key, name, executor.submit(_run_buffered_check, name, argv, cwd=cwd))
            for key, name, argv, cwd in specs
        ]
        for key, name, future in futures:
            returncode, output = future.result()
            results[key] = _emit_check(name, returncode, output)
    return results


def full_checks(
    scratch: Path,
    signin: Path | None,
    *,
    include_lint: bool = False,
) -> dict[str, int]:
    specs: list[tuple[str, str, list[str], Path]] = []
    if include_lint:
        specs.extend(
            [
                (
                    "ruff",
                    "Ruff lint",
                    [sys.executable, "-m", "ruff", "check", "."],
                    ROOT,
                ),
                (
                    "format",
                    "Ruff format",
                    [sys.executable, "-m", "ruff", "format", "--check", "."],
                    ROOT,
                ),
            ]
        )
    if signin is not None:
        specs.append(("signin-tests", "sign-in tests", ["npm", "test"], signin))
    specs.extend(
        [
            ("pytest", "pytest", [sys.executable, "-m", "pytest"], ROOT),
            (
                "mypy",
                "mypy",
                [sys.executable, "-m", "mypy", "src", "tests", "scripts"],
                ROOT,
            ),
            (
                "build",
                "distribution build",
                ["uv", "build", "--out-dir", str(scratch / "dist")],
                ROOT,
            ),
        ]
    )
    return _run_parallel_checks(specs)


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Drift from its public CLI.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--full", action="store_true", help="include the full local CI gate"
    )
    modes.add_argument("--docs-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--base", help="trusted base revision for change-scoped checks")
    args = parser.parse_args()
    proof: dict[str, object] = {"schema_version": 1, "status": "failed"}
    try:
        pin = (ROOT / ".python-version").read_text().strip()
        interpreter = sys.version.split()[0]
        if pin != interpreter:
            raise ValueError(f"expected Python {pin}, found {interpreter}")
        base = (
            args.base
            or git(ROOT, "merge-base", "HEAD", "refs/remotes/origin/main").strip()
        )
        base = git(ROOT, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
        tracked_diff = ("diff", "--no-ext-diff", "--binary", "HEAD")
        before = git(ROOT, *tracked_diff)
        feature_map = FeatureMap.model_validate(
            json.loads(
                (VERIFICATION / "feature-map.json").read_bytes(),
                object_pairs_hook=unique_keys,
                parse_constant=invalid_constant,
            )
        )
        proof.update(
            revision=git(ROOT, "rev-parse", "HEAD").strip(),
            base=base,
            python=interpreter,
            tracked_tree_dirty=bool(before),
            fixture_kind=feature_map.fixture_kind,
        )
        tracked = paths(ROOT, "ls-files")
        changed = changed_paths(ROOT, base)
        with tempfile.TemporaryDirectory(prefix="drift-verify-") as temporary:
            scratch = Path(temporary).resolve()
            signin = None
            checks: dict[str, int] = {}
            needs_js = needs_javascript_parser(ROOT, tracked, changed)
            package = scratch / "chatgpt-signin"
            signin_future: Future[tuple[int, str]] | None = None
            with ThreadPoolExecutor(max_workers=len(feature_map.flows) + 2) as executor:
                if needs_js:
                    checks["signin-dependencies"] = install_signin(package)
                    if checks["signin-dependencies"] == 0:
                        signin = package
                elif args.full:
                    signin_future = executor.submit(_install_signin_buffered, package)
                violations_future = executor.submit(
                    check_repository, ROOT, base, tracked, changed, signin
                )
                flow_futures = {
                    name: executor.submit(run_flow, name, flow, scratch)
                    for name, flow in feature_map.flows.items()
                }
                violations = violations_future.result()
                flows = {name: future.result() for name, future in flow_futures.items()}
                if signin_future is not None:
                    returncode, output = signin_future.result()
                    checks["signin-dependencies"] = _emit_check(
                        "sign-in dependencies", returncode, output
                    )
                    if returncode == 0:
                        signin = package
            proof["repository_rules"] = violations
            proof["flows"] = flows
            checks["whitespace"] = local_check(
                "Git whitespace", ["git", "diff", "--check", base]
            )
            if args.full:
                checks.update(full_checks(scratch, signin, include_lint=True))
            elif args.docs_only:
                checks.update(
                    _run_parallel_checks(
                        [
                            (
                                "ruff",
                                "Ruff lint",
                                [sys.executable, "-m", "ruff", "check", "."],
                                ROOT,
                            ),
                            (
                                "format",
                                "Ruff format",
                                [
                                    sys.executable,
                                    "-m",
                                    "ruff",
                                    "format",
                                    "--check",
                                    ".",
                                ],
                                ROOT,
                            ),
                        ]
                    )
                )
            checks["tracked_tree_unchanged"] = int(git(ROOT, *tracked_diff) != before)
            proof["checks"] = checks
        proof["scratch_removed"] = not scratch.exists()
        if (
            not any(violations.values())
            and all(flow["status"] == "passed" for flow in flows.values())
            and not any(checks.values())
            and proof["scratch_removed"]
        ):
            proof["status"] = "passed"
    except SyntaxError as error:
        proof["error"] = f"{error.filename}:{error.lineno}: {error.msg}"
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        proof["error"] = str(error)
    print(json.dumps(proof, indent=2, sort_keys=True))
    return int(proof["status"] != "passed")


if __name__ == "__main__":
    sys.exit(main())

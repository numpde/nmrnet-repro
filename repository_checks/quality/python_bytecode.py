"""Find missing bytecode suppression in literal first-party Python launches.

This is a literal-form check, not a shell/data-flow parser. It does not prove
computed argv/executables, Docker options after --entrypoint, shared Docker arrays, arbitrary env variables, shell
functions, conditional exports or stdin programs. Entrypoint declarations alone
are not launches. Explicit pip/venv/build/bytecode compiler operations are exempt.
"""

from provider_core.container_guard import require_container

require_container()

import ast
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int

    def diagnostic(self):
        return f"{self.path}:{self.line}: put -B before the Python payload; -I/-E ignore PYTHONDONTWRITEBYTECODE."


_COMPILERS = {"pip", "venv", "ensurepip", "build", "setuptools", "compileall", "py_compile"}

_SKIP = {
    "NMRNetplusplus",
    ".git",
    ".agents",
    ".codex",
    ".aws",
    "secrets",
    "tests",
    "test",
    "fixtures",
    "docs",
    "notes",
    "vendor",
    "vendored",
    "third_party",
    "bootstrap",
    "generated",
    "node_modules",
    "dependencies",
    ".venv",
    "venv",
    "__pycache__",
    ".work",
    ".cache",
    "build",
    "dist",
    "release-artifacts",
}

_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?$")
_ENV = "PYTHONDONTWRITEBYTECODE"


def production_files(root):
    files = []

    for (directory, children, names) in os.walk(root):
        children[:] = [
            name
            for name in children
            if (name not in _SKIP) and not name.startswith(".") and not (Path(directory) / name).is_symlink()
        ]

        for name in names:
            path = Path(directory) / name

            if (
                not path.is_symlink() and
                path.is_file() and
                ((path.suffix in {".sh", ".py", ".mk"}) or (name in {"Makefile", "GNUmakefile"}))
            ):
                files.append(path)

    return sorted(files)


def _python(value):
    return (
        (type(value) is str) and
        (
            _PYTHON.fullmatch(value.rsplit("$(", 1)[-1].lstrip("(").rsplit("/", 1)[-1]) is not None
        )
    )


def _inline_imports(source):
    try:
        tree = ast.parse(source)
    # silent-defaults: allow-exception-outcome -- The target interpreter may accept syntax this checker cannot parse; require bytecode suppression rather than assume no first-party imports.
    except SyntaxError:
        return True

    modules = {
        name.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for name in node.names
    }

    modules.update(
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    )

    return bool(modules - sys.stdlib_module_names - _COMPILERS)


def _needs_flag(arguments, env_enabled):
    disabled = isolated = False
    index = 0

    while index < len(arguments):
        item = arguments[index]

        if (item is None) or ("[@]" in item) or (item in {"$@", "$*"}):
            return False  # Unknown argv expansion cannot be classified literally.

        if item in {"-m", "-c"}:
            if ((index + 1) == len(arguments)) or (arguments[index + 1] is None):
                return False

            payload = arguments[index + 1]

            if (item == "-m") and (payload.split(".")[0] in _COMPILERS):
                return False

            if (item == "-c") and not _inline_imports(payload):
                return False

            return (not disabled) and (isolated or (not env_enabled))

        if item == "-":
            return False  # Heredoc/stdin programs are a documented boundary.

        if item == "--":
            return ((index + 1) < len(arguments)) and (not disabled) and (isolated or (not env_enabled))

        if item.startswith("-"):
            if item in {"-W", "-X"}:
                index += 2

                continue

            if not re.fullmatch(r"-[BEISOPqsubvix]+", item):
                return False  # Unknown switches are not assumed to be payload.

            disabled |= "B" in item[1:]
            isolated |= ("I" in item[1:]) or ("E" in item[1:])
        else:
            return (not disabled) and (isolated or (not env_enabled))

        index += 1

    return False


def _logical_lines(source):
    (pending, first) = ("", 1)

    for (number, line) in enumerate(source.splitlines(), 1):
        if not pending:
            first = number

        if line.endswith("\\"):
            pending += line[:-1] + " "
        else:
            yield (first, pending + line)
            pending = ""

    if pending:
        yield (first, pending)


def shell_findings(path, source):
    findings = []
    (global_env, preface) = (False, (path.name not in {"Makefile", "GNUmakefile"}) and (path.suffix != ".mk"))

    for (number, line) in _logical_lines(source):
        if preface and re.fullmatch(r"export PYTHONDONTWRITEBYTECODE=['\"]?1['\"]?", line):
            global_env = True

            continue

        if re.match(r"\s*(?:if\b|case\b|for\b|while\b|function\b|\w+\(\))", line):
            preface = False

        if re.search(r"(?:unset\s+PYTHONDONTWRITEBYTECODE|PYTHONDONTWRITEBYTECODE=(?!['\"]?1\b))", line):
            global_env = False

        try:
            tokens = shlex.split(line, comments=True)
        except ValueError:
            continue  # Multiline quoted command construction needs owner review.

        if (not tokens) or (tokens[0].lstrip("@") in {"echo", "printf"}):
            continue

        for (index, token) in enumerate(tokens):
            if not _python(token.lstrip("@")):
                continue

            entrypoint = (index > 0) and (tokens[index - 1] == "--entrypoint")

            # silent-defaults: allow-contract -- Docker entrypoints skip the image token before the Python arguments.
            arguments = tokens[index + (2 if entrypoint else 1) :]

            if entrypoint and ((index + 1) < len(tokens)) and tokens[index + 1].startswith("--"):
                continue  # Docker option/environment ordering is not parsed.

            # An array declaration ending at the entrypoint has no program.
            if (not arguments) or (arguments[0] == ")"):
                continue

            if entrypoint and line.lstrip().startswith("command+=(") and not line.rstrip().endswith(")"):
                continue  # A partial Docker argv has not yet selected an image.

            if (
                (index > 0) and
                (not entrypoint) and
                not arguments[0].startswith("-") and
                not arguments[0].rstrip(")").endswith((".py", ".pyz"))
            ):
                continue  # E.g. helper(image, python3, uid, gid), not a launch.

            prefix = tokens[:index]

            # silent-defaults: allow-contract -- A Docker entrypoint cannot inherit the host shell's bytecode setting.
            enabled = False if entrypoint else global_env

            for (position, value) in enumerate(prefix):
                if (
                    (value in {"-i", "--ignore-environment", "--unset=" + _ENV}) or
                    (
                        (value == "-u") and ((position + 1) < len(prefix)) and (prefix[position + 1] == _ENV)
                    )
                ):
                    enabled = False
                elif (
                    value.startswith(_ENV + "=") and
                    (
                        (entrypoint and (position > 0) and (prefix[position - 1] == "--env")) or
                        ((not entrypoint) and ((position == 0) or (prefix[position - 1] != "--env")))
                    )
                ):
                    enabled = (value == (_ENV + "=1"))

            isolated = _needs_flag(arguments, True)

            if entrypoint and any(("[@]" in value) for value in prefix) and (not isolated):
                continue  # Shared creation/env argv is not visible at this site.

            if _needs_flag(arguments, enabled):
                findings.append(Finding(path, number))

    return sorted(set(findings), key=lambda finding: finding.line)


def _value(node):
    if isinstance(node, ast.Constant) and (type(node.value) is str):
        return node.value

    if (
        isinstance(node, ast.Attribute) and
        isinstance(node.value, ast.Name) and
        (node.value.id == "sys") and
        (node.attr == "executable")
    ):
        return "python3"

    return None


def _env_enabled(node):
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _env_enabled(node.right)  # Only a literal right-hand override wins.

    if isinstance(node, ast.Dict):
        for (key, value) in reversed(list(zip(node.keys, node.values, strict=True))):
            if key is None:
                return False  # A later dictionary expansion may override it.

            if _value(key) == _ENV:
                return (_value(value) == "1")

    return False


def python_findings(path, source):
    findings = []

    for node in ast.walk(ast.parse(source, filename=str(path))):
        if not isinstance(node, ast.Call) or (not node.args):
            continue

        function = node.func

        if not isinstance(function, ast.Name | ast.Attribute):
            continue

        name = function.attr if isinstance(function, ast.Attribute) else function.id

        if name not in {"run", "Popen", "call", "check_call", "check_output"}:
            continue

        argv = node.args[0]

        if not isinstance(argv, (ast.List, ast.Tuple)) or (not argv.elts) or not _python(_value(argv.elts[0])):
            continue

        values = [_value(value) for value in argv.elts[1:]]
        enabled = any(((keyword.arg == "env") and _env_enabled(keyword.value)) for keyword in node.keywords)

        if _needs_flag(values, enabled):
            findings.append(Finding(path, node.lineno))

    return findings


def findings(path, source):
    return python_findings(path, source) if path.suffix == ".py" else shell_findings(path, source)


def scan(root):
    return [
        finding
        for path in production_files(root)
        for finding in findings(path.relative_to(root), path.read_text())
    ]

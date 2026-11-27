"""Netlist safety policy: what a netlist may make ngspice read or execute.

ngspice executes `.control` blocks even in batch mode, and those can run arbitrary shell
commands (`shell`), load shared libraries (`codemodel`, `pre_osdi`), or read/write any file.
Netlist directives such as `.include`, `.lib`, and `file=` instance/model parameters make
ngspice open files. An MCP client (or text injected into an agent's context) can submit any
netlist, so these are checked before every simulation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

_INCLUDE_RE = re.compile(
    r"^\s*\.(include|inc|lib)\b\s+(\"[^\"]*\"|'[^']*'|\S+)(.*)$",
    re.IGNORECASE,
)
_FILE_PARAM_RE = re.compile(
    r"\b([A-Za-z_]*file)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s()]+)",
    re.IGNORECASE,
)
_CONTROL_RE = re.compile(r"^\s*\.control\b", re.IGNORECASE)
_MAX_INCLUDE_DEPTH = 16


class NetlistPolicyError(ValueError):
    """Raised when a netlist uses a construct that the server policy forbids."""


@dataclass
class NetlistScan:
    """Result of scanning a netlist and everything it includes."""

    files: list[Path] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)

    @property
    def combined_text(self) -> str:
        return "\n".join(self.texts)


def _unquote(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def _resolve(token: str, base_dir: Path) -> Path:
    candidate = Path(_unquote(token)).expanduser()
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    return candidate.resolve()


def _strip_comment(line: str) -> str | None:
    stripped = line.lstrip()
    if not stripped or stripped.startswith("*"):
        return None
    # Inline comments: ';' anywhere, or '$ ' preceded by whitespace (ngspice conventions).
    for marker in (";", " $ ", "\t$ "):
        idx = stripped.find(marker)
        if idx != -1:
            stripped = stripped[:idx]
    return stripped


def scan_netlist(
    netlist_text: str,
    base_dir: str | Path,
    *,
    is_path_allowed: Callable[[Path], bool] | None = None,
    allow_control: bool = False,
) -> NetlistScan:
    """Check `netlist_text` (and, recursively, every file it includes) against the policy.

    Raises NetlistPolicyError on the first violation. Returns the scanned files and their
    texts so callers can, e.g., validate parameter names against included libraries too.
    """
    scan = NetlistScan()
    seen: set[Path] = set()

    def visit(text: str, origin: str, base: Path, depth: int) -> None:
        scan.texts.append(text)
        lines = text.splitlines()
        if not allow_control and lines and lines[0].strip().lower().startswith("*ng_script"):
            raise NetlistPolicyError(
                f"{origin}: '*ng_script' control scripts are not allowed "
                "(start the server with --allow-control to permit them)."
            )
        for line_no, raw_line in enumerate(lines, start=1):
            line = _strip_comment(raw_line)
            if line is None:
                continue
            if not allow_control and _CONTROL_RE.match(line):
                raise NetlistPolicyError(
                    f"{origin} line {line_no}: '.control' blocks are not allowed because they can run "
                    "shell commands and access arbitrary files. Use analysis statements (.op/.dc/.ac/.tran) "
                    "and the server's metric extraction instead, or start the server with --allow-control "
                    "for trusted netlists."
                )
            refs: list[tuple[str, str, bool]] = []
            inc = _INCLUDE_RE.match(line)
            if inc:
                directive, token, rest = inc.groups()
                is_section_header = directive.lower() == "lib" and not rest.strip()
                if not is_section_header:
                    refs.append((f".{directive.lower()}", token, True))
            else:
                for match in _FILE_PARAM_RE.finditer(line):
                    refs.append((f"{match.group(1)}=", match.group(2), False))

            for kind, token, recurse in refs:
                path = _resolve(token, base)
                if is_path_allowed is not None and not is_path_allowed(path):
                    raise NetlistPolicyError(
                        f"{origin} line {line_no}: {kind} references {path}, which is outside the allowed "
                        "directories. Copy it into the workspace or start the server with --allow-path DIR."
                    )
                if not recurse or path in seen:
                    continue
                seen.add(path)
                scan.files.append(path)
                if depth >= _MAX_INCLUDE_DEPTH:
                    raise NetlistPolicyError(f"{origin}: .include nesting deeper than {_MAX_INCLUDE_DEPTH} levels.")
                if path.is_file():
                    try:
                        child = path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue  # ngspice will report the unreadable include itself
                    visit(child, str(path), path.parent, depth + 1)

    visit(netlist_text, "netlist", Path(base_dir), 0)
    return scan

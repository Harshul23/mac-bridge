"""Shared secret redaction and sensitive-file filtering helpers for mac-bridge."""

from __future__ import annotations

import math
import os
import re
from pathlib import Path

REDACTED = "[REDACTED]"

_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "dist", "build", "__pycache__"}
_GENERIC_VALUES = {"true", "false", "null", "none", "localhost", "127.0.0.1", "0.0.0.0"}

_PREFIX_PATTERNS = (
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bsk-(?:proj-|svcacct-|ant-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/-]{12,}=*"),
    re.compile(
        r"(?i)\b(token|password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key|authorization)"
        r"([\"']?\s*[:=]\s*[\"']?)([^\s\"'`]{6,})"
    ),
)

# Candidate tokens for entropy check (avoid matching URLs/paths directly by checking context).
_ENTROPY_TOKEN_RE = re.compile(r"(?<![/\w.-])([A-Za-z0-9_+/=-]{20,})(?![/\w.-])")
_HEX_40_RE = re.compile(r"^[0-9a-f]{40}$")


def is_sensitive_path(path_str: str) -> bool:
    """Return True if path matches .env*, *.pem, *key*, *secret*, *credential*, or config.json."""
    cleaned = path_str.strip().strip('"').strip("'")
    if not cleaned:
        return False
    parts = [p.lower() for p in Path(cleaned).parts if p not in ("", ".", "/")]
    for part in parts:
        if (
            part.startswith(".env")
            or part.endswith(".pem")
            or "key" in part
            or "secret" in part
            or "credential" in part
            or part == "config.json"
        ):
            return True
    return False


def filter_git_status_lines(raw: str) -> list[str]:
    """Filter `git status --short` lines to exclude sensitive files."""
    kept: list[str] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        # Format is `XY path` or `XY old -> new`
        path_part = line[3:].strip() if len(line) > 3 else line.strip()
        candidates = [p.strip() for p in path_part.split("->")] if " -> " in path_part else [path_part]
        if any(is_sensitive_path(c) for c in candidates):
            continue
        kept.append(line)
    return kept


def filter_git_diff_stat(raw: str) -> list[str]:
    """Filter `git diff --stat` lines to exclude sensitive files."""
    kept: list[str] = []
    file_lines_seen = 0
    file_lines_kept = 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        if "|" in line:
            file_lines_seen += 1
            path_part = line.split("|", 1)[0].strip()
            # Handle renames like `a => b` or `{a => b}`
            if " => " in path_part:
                left, right = path_part.split(" => ", 1)
                if is_sensitive_path(left.strip("{} ")) or is_sensitive_path(right.strip("{} ")):
                    continue
            elif is_sensitive_path(path_part):
                continue
            file_lines_kept += 1
            kept.append(line)
        else:
            # Summary line (`N files changed, ...`) - keep only if at least one non-sensitive file remained
            # or if no per-file lines existed.
            if file_lines_seen == 0 or file_lines_kept > 0:
                kept.append(line)
    return kept


def _strip_env_value(raw_val: str) -> str:
    val = raw_val.strip()
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        return val[1:-1]
    # Unquoted value: strip trailing inline comment if preceded by whitespace
    if " #" in val:
        val = val.split(" #", 1)[0].rstrip()
    return val


def load_env_secrets(project_dir: Path, max_depth: int = 2) -> list[str]:
    """Collect exact secret values from `.env*` files in `project_dir`, sorted longest-first."""
    if not project_dir.is_dir():
        return []
    env_files: list[Path] = []
    root_depth = len(project_dir.resolve().parts)
    for cur_root, dirnames, filenames in os.walk(project_dir):
        cur_path = Path(cur_root)
        depth = len(cur_path.resolve().parts) - root_depth
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        if depth >= max_depth:
            dirnames[:] = []
        for fname in filenames:
            if fname == ".env" or fname.startswith(".env."):
                env_files.append(cur_path / fname)

    secrets: set[str] = set()
    for env_file in env_files:
        try:
            content = env_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[len("export "):].lstrip()
            if "=" not in stripped:
                continue
            _, raw_val = stripped.split("=", 1)
            val = _strip_env_value(raw_val)
            if len(val) >= 6 and val.lower() not in _GENERIC_VALUES:
                secrets.add(val)

    return sorted(secrets, key=len, reverse=True)


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    length = len(s)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _is_high_entropy_secret(token: str) -> bool:
    if _HEX_40_RE.fullmatch(token):
        return False
    # Ignore filesystem paths (e.g. /Users/foo/bar/baz)
    if token.startswith("/") or (token.count("/") >= 2 and "+" not in token and "=" not in token):
        return False
    # Ignore snake_case / kebab-case prose identifiers with only lowercase + separator
    if re.fullmatch(r"[a-z]+([_-][a-z]+)+", token):
        return False
    classes = sum([
        any(c.islower() for c in token),
        any(c.isupper() for c in token),
        any(c.isdigit() for c in token),
        any(c in "+/=_-" for c in token),
    ])
    if classes < 2:
        return False
    if classes == 2 and len(token) < 28:
        return False
    return _shannon_entropy(token) >= 3.6


def redact_text(text: str, env_secrets: list[str] | None = None) -> str:
    """Redact exact .env values, common secret prefixes, key=value secrets, and high-entropy tokens."""
    if not text:
        return text

    out = text
    for secret in env_secrets or ():
        if secret and secret in out:
            out = out.replace(secret, REDACTED)

    # Prefix and key=value patterns
    out = _PREFIX_PATTERNS[0].sub(REDACTED, out)
    out = _PREFIX_PATTERNS[1].sub(REDACTED, out)
    out = _PREFIX_PATTERNS[2].sub(REDACTED, out)
    out = _PREFIX_PATTERNS[3].sub(REDACTED, out)
    out = _PREFIX_PATTERNS[4].sub(REDACTED, out)
    out = _PREFIX_PATTERNS[5].sub(REDACTED, out)
    out = _PREFIX_PATTERNS[6].sub(lambda m: m.group(1) + REDACTED, out)
    out = _PREFIX_PATTERNS[7].sub(lambda m: m.group(1) + m.group(2) + REDACTED, out)

    # High-entropy standalone tokens
    out = _ENTROPY_TOKEN_RE.sub(
        lambda m: REDACTED if _is_high_entropy_secret(m.group(1)) else m.group(1),
        out,
    )
    return out


def truncate_comment(text: str, max_chars: int = 6000) -> str:
    """Truncate markdown comment safely to <= max_chars, closing any open code fence."""
    limit = max(int(max_chars), 500)
    if len(text) <= limit:
        return text
    suffix = "\n\n*(truncated to max_comment_chars)*"
    closing_fence = "\n```"
    budget = max(0, limit - len(suffix) - len(closing_fence))
    head = text[:budget].rstrip()
    if head.count("```") % 2 == 1:
        head += closing_fence
    return (head + suffix)[:limit]

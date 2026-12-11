"""Parse a unified diff (what `git diff` and GitHub produce) into structured files and hunks."""

from __future__ import annotations

import re

from .models import DiffLine, FileDiff, Hunk

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _strip_prefix(path: str) -> str:
    path = path.strip()
    if path.startswith(("a/", "b/")):
        return path[2:]
    return path


def parse_diff(diff_text: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    current: FileDiff | None = None
    hunk: Hunk | None = None
    old_no = new_no = 0

    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            parts = raw.split(" ")
            path = _strip_prefix(parts[-1]) if len(parts) >= 4 else ""
            current = FileDiff(path=path)
            files.append(current)
            hunk = None
            continue
        if current is None:
            continue

        m = HUNK_RE.match(raw)
        if m:
            old_no = int(m.group(1))
            new_no = int(m.group(3))
            hunk = Hunk(header=raw)
            current.hunks.append(hunk)
            continue

        if hunk is None:
            # File header area (between "diff --git" and the first "@@")
            if raw.startswith("new file mode"):
                current.status = "added"
            elif raw.startswith("deleted file mode"):
                current.status = "deleted"
            elif raw.startswith("rename from "):
                current.old_path = raw[len("rename from ") :]
                current.status = "renamed"
            elif raw.startswith("rename to "):
                current.path = raw[len("rename to ") :]
            elif raw.startswith("+++ "):
                target = raw[4:].strip()
                if target != "/dev/null":
                    current.path = _strip_prefix(target)
            continue

        if raw.startswith("+"):
            hunk.lines.append(DiffLine(kind="+", text=raw[1:], new_lineno=new_no))
            new_no += 1
        elif raw.startswith("-"):
            hunk.lines.append(DiffLine(kind="-", text=raw[1:], old_lineno=old_no))
            old_no += 1
        elif raw.startswith(" ") or raw == "":
            hunk.lines.append(
                DiffLine(kind=" ", text=raw[1:], new_lineno=new_no, old_lineno=old_no)
            )
            new_no += 1
            old_no += 1
        # "\ No newline at end of file" and anything else is ignored

    return [f for f in files if f.path]


def render_with_line_numbers(lines: list[DiffLine]) -> str:
    """Render diff lines so the model can cite exact new-file line numbers.

    L42 + added line
    L43   context line
        - removed line (no new-file number, can't be commented on)
    """
    out = []
    for ln in lines:
        if ln.kind == "-":
            out.append(f"      - {ln.text}")
        else:
            out.append(f"L{ln.new_lineno:<4} {ln.kind} {ln.text}")
    return "\n".join(out)

from pathlib import Path

from reviewbot.diff_parser import parse_diff

SAMPLE = (Path(__file__).parent / "fixtures" / "sample.diff").read_text()


def _line_of(fd, text):
    return next(ln.new_lineno for h in fd.hunks for ln in h.lines if text in ln.text and ln.kind == "+")


def test_parses_all_files_and_statuses():
    files = {f.path: f for f in parse_diff(SAMPLE)}
    assert set(files) == {
        "app/users.py", "app/utils.py", "package-lock.json", "README.md", "app/old_module.py"
    }
    assert files["app/old_module.py"].status == "deleted"
    assert files["app/users.py"].status == "modified"


def test_new_file_line_numbers_are_correct():
    users = next(f for f in parse_diff(SAMPLE) if f.path == "app/users.py")
    # hunk starts at new line 1: "import sqlite3" is 1, "import subprocess" is 2
    assert _line_of(users, "import subprocess") == 2
    # line numbers keep increasing through context and added lines, skipping removed ones
    nums = [ln.new_lineno for h in users.hunks for ln in h.lines if ln.new_lineno]
    assert nums == list(range(1, len(nums) + 1))


def test_hunk_starting_mid_file():
    utils = next(f for f in parse_diff(SAMPLE) if f.path == "app/utils.py")
    # hunk header says +10, and "def load_plugin" comes after 3 context lines
    assert _line_of(utils, "def load_plugin") == 13


def test_commentable_lines_exclude_removed():
    users = next(f for f in parse_diff(SAMPLE) if f.path == "app/users.py")
    lines = users.commentable_lines()
    assert _line_of(users, "API_KEY") in lines
    assert all(isinstance(n, int) for n in lines)


def test_new_file_and_rename():
    diff = """diff --git a/new.py b/new.py
new file mode 100644
index 0000000..1234567
--- /dev/null
+++ b/new.py
@@ -0,0 +1,2 @@
+x = 1
+y = 2
diff --git a/old_name.py b/new_name.py
similarity index 90%
rename from old_name.py
rename to new_name.py
"""
    files = {f.path: f for f in parse_diff(diff)}
    assert files["new.py"].status == "added"
    assert [ln.new_lineno for ln in files["new.py"].hunks[0].lines] == [1, 2]
    assert files["new_name.py"].status == "renamed"
    assert files["new_name.py"].old_path == "old_name.py"

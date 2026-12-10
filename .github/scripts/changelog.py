#!/usr/bin/env python3
"""Changelog helpers for workflow-driven squash merges.

Subcommands:
  pr-message    Build the squash commit message from PR_TITLE, PR_NUMBER and PR_BODY
                (environment variables). Prints the message to stdout; exits 1 on errors.
  check-commit  Validate a commit message read from stdin. Use --parents N to pass the
                number of parents of the commit. Exits 1 on errors.
  override      Print the BEGIN_COMMIT_OVERRIDE contents of PR_BODY, if any.

PR descriptions must contain exactly one fenced block with info string 'changelog',
holding one conventional commit entry per line (any type, but no breaking changes or
Release-As), for example:

    ```changelog
    fix: `fcli ssc issue list`: Fix something (fixes #123)
    feat: `fcli fod sast-scan start`: Add something
    ```

The block must contain at least one entry; PRs without user-facing changes should use
types like 'ci:' or 'chore:' that don't produce release notes. Lines starting with '#'
are ignored, allowing PR templates to include instructions inside the block.
"""
import os
import re
import sys

# Types that release-please splits multi-entry commit bodies on, plus 'deps'.
ENTRY_TYPES = ("feat", "fix", "docs", "style", "refactor", "perf", "test",
               "build", "ci", "chore", "revert", "deps")
ENTRY_RE = re.compile(r"^(%s)(\([^()\s]+\))?: \S.*$" % "|".join(ENTRY_TYPES))
BREAKING_TYPE_RE = re.compile(r"^\w+(\([^()]*\))?!:")
FORBIDDEN_RE = re.compile(
    r"BREAKING[ -]CHANGE|Release-As|(BEGIN|END)_(COMMIT_OVERRIDE|NESTED_COMMIT)",
    re.IGNORECASE)
BLOCK_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*changelog[ \t]*\n(.*?)^[ \t]*\1[ \t]*$",
                      re.MULTILINE | re.DOTALL)
OVERRIDE_RE = re.compile(r"BEGIN_COMMIT_OVERRIDE(.*?)(END_COMMIT_OVERRIDE|$)", re.DOTALL)
TITLE_PREFIX_RE = re.compile(r"^\w+(\([^()]*\))?!?:\s*")
TITLE_PR_SUFFIX_RE = re.compile(r"\s*\(#\d+\)\s*$")
SUBJECT_RE = re.compile(r"^chore: .+ \(#\d+\)$")
TRAILER_RE = re.compile(r"^(Co-authored-by|Signed-off-by): ", re.IGNORECASE)
RELEASE_SUBJECT_RES = (
    re.compile(r"^chore\([^()]+\): release \S+$"),
    re.compile(r"^Merge pull request #\d+ from \S+/release-please--branches--"),
)


def normalize(text):
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def check_entry(line, where):
    if FORBIDDEN_RE.search(line):
        return ["%s: breaking change, Release-As and override/nested commit markers are not allowed: %s"
                % (where, line)]
    if BREAKING_TYPE_RE.match(line):
        return ["%s: breaking change marker '!' is not allowed: %s" % (where, line)]
    if not ENTRY_RE.match(line):
        return ["%s: not a valid entry; expected '<%s>[(scope)]: <description>': %s"
                % (where, "|".join(ENTRY_TYPES), line)]
    return []


def pr_entries(body):
    blocks = BLOCK_RE.findall(normalize(body))
    if len(blocks) != 1:
        return None, ["PR description must contain exactly one ```changelog block (found %d)" % len(blocks)]
    entries, errors = [], []
    for nr, raw in enumerate(blocks[0][1].split("\n"), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        errors += check_entry(line, "changelog block line %d" % nr)
        entries.append(line)
    if not entries:
        errors.append("changelog block must contain at least one entry; use for example 'ci: ...' "
                      "or 'chore: ...' for changes that should not appear in release notes")
    return entries, errors


def check_subject_text(subject):
    return ["contains forbidden marker: " + subject] if FORBIDDEN_RE.search(subject) else []


def pr_message():
    title = os.environ.get("PR_TITLE", "")
    number = os.environ.get("PR_NUMBER", "")
    body = os.environ.get("PR_BODY", "")
    errors = []
    if OVERRIDE_RE.search(normalize(body)):
        errors.append("PR description must not contain BEGIN_COMMIT_OVERRIDE; use the ```changelog block instead")
    entries, entry_errors = pr_entries(body)
    errors += entry_errors
    summary = TITLE_PR_SUFFIX_RE.sub("", TITLE_PREFIX_RE.sub("", title.strip()))
    if not summary:
        errors.append("PR title must not be empty")
    if not number.isdigit():
        errors.append("PR_NUMBER must be numeric")
    subject = "chore: %s (#%s)" % (summary, number)
    errors += ["PR title " + e for e in check_subject_text(subject)]
    if errors:
        return fail(errors)
    print(subject)
    if entries:
        print()
        print("\n\n".join(entries))
    return 0


def check_commit(parents):
    lines = normalize(sys.stdin.read()).rstrip("\n").split("\n")
    subject = lines[0]
    if any(r.match(subject) for r in RELEASE_SUBJECT_RES):
        print("Release commit, skipping checks: " + subject)
        return 0
    errors = []
    if parents != 1:
        errors.append("expected a squash commit with 1 parent, found %d parents" % parents)
    if not SUBJECT_RE.match(subject):
        errors.append("subject must have format 'chore: <summary> (#<PR>)': " + subject)
    errors += check_subject_text(subject)
    body = lines[1:]
    if body and body[0].strip():
        errors.append("subject must be followed by a blank line")
    prev_blank = True
    for nr, raw in enumerate(body, 2):
        line = raw.strip()
        if not line:
            prev_blank = True
            continue
        if TRAILER_RE.match(line):
            continue
        errors += check_entry(line, "line %d" % nr)
        if not prev_blank:
            errors.append("line %d: entries must be separated by blank lines: %s" % (nr, line))
        prev_blank = False
    return fail(errors) if errors else 0


def override():
    m = OVERRIDE_RE.search(normalize(os.environ.get("PR_BODY", "")))
    if m:
        print(m.group(1).strip())
    return 0


def fail(errors):
    prefix = "::error::" if os.environ.get("GITHUB_ACTIONS") else "ERROR: "
    for e in errors:
        print(prefix + e, file=sys.stderr)
    return 1


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "pr-message":
        return pr_message()
    if cmd == "check-commit":
        parents = int(argv[argv.index("--parents") + 1]) if "--parents" in argv else 1
        return check_commit(parents)
    if cmd == "override":
        return override()
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

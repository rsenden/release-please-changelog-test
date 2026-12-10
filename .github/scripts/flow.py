#!/usr/bin/env python3
"""Git and GitHub operations for the PR merge and release workflows.

Workflows call this script rather than embedding shell logic, so shared logic like
check verification, fast-forwarding and override detection is implemented once.
Requires git, an authenticated gh CLI (GH_TOKEN) and GITHUB_REPOSITORY. Expected
failures are reported as '::error::' annotations with exit code 1.

Run 'flow.py <command> --help' for command options.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

import changelog

DEV, REL = "dev/", "rel/"
OK_CONCLUSIONS = {"success", "skipped", "neutral"}
STATE_RANK = {"success": 0, "pending": 1, "failure": 2}
WRITE_PERMISSIONS = {"admin", "maintain", "write"}


class Refused(Exception):
    """Expected failure; each error is reported separately."""

    def __init__(self, *errors):
        super().__init__("; ".join(errors))
        self.errors = list(errors)


# ---- Helpers -----------------------------------------------------------------------

def run(cmd, check=True):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError("'%s' failed (exit %d): %s" % (" ".join(cmd[:3]), p.returncode, p.stderr.strip()))
    return p


def git(*args):
    return run(["git", *args]).stdout.strip()


def is_ancestor(ancestor, commit):
    return run(["git", "merge-base", "--is-ancestor", ancestor, commit], check=False).returncode == 0


def repo():
    return os.environ["GITHUB_REPOSITORY"]


def gh_api(path, *args):
    return run(["gh", "api", "repos/%s/%s" % (repo(), path), *args]).stdout


def gh_json(path, *args):
    return json.loads(gh_api(path, *args))


def gh_list(path, key=None):
    """All items of a paginated list endpoint; key selects the array in object responses."""
    out = gh_api(path, "--paginate", "--jq", ".%s[] | tojson" % (key or ""))
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def comment(number, body):
    gh_api("issues/%s/comments" % number, "-f", "body=" + body)


def run_url():
    return "%s/%s/actions/runs/%s" % (os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
                                     repo(), os.environ.get("GITHUB_RUN_ID", "?"))


def summary(markdown):
    print(markdown)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(markdown + "\n")


def output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write("%s=%s\n" % (name, value))


def annotate(level, msg):
    if os.environ.get("GITHUB_ACTIONS"):
        msg = msg.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print("::%s::%s" % (level, msg), file=sys.stderr)
    else:
        print("%s: %s" % (level.upper(), msg), file=sys.stderr)


def code_block(text):
    return "```\n%s\n```" % (text or "<none>")


def counterpart(branch, from_prefix, to_prefix):
    if not branch.startswith(from_prefix):
        raise Refused("%s is not a %s* branch" % (branch, from_prefix))
    return to_prefix + branch[len(from_prefix):]


def merged_prs(commit):
    """PRs that were merged as the given commit (squash merge or merge commit)."""
    return [pr for pr in gh_list("commits/%s/pulls" % commit) if pr.get("merge_commit_sha") == commit]


def get_pr(number):
    return gh_json("pulls/%s" % number)


# ---- Checks ------------------------------------------------------------------------

def check_states(sha):
    """Latest state ('success', 'pending' or 'failure') per check run name and status context."""
    states = {}

    def add(name, state):
        if STATE_RANK[state] >= STATE_RANK.get(states.get(name), -1):
            states[name] = state

    for r in gh_list("commits/%s/check-runs" % sha, "check_runs"):
        add(r["name"], "pending" if r["status"] != "completed"
            else "success" if r["conclusion"] in OK_CONCLUSIONS else "failure")
    for s in gh_json("commits/%s/status" % sha)["statuses"]:
        add(s["context"], {"success": "success", "pending": "pending"}.get(s["state"], "failure"))
    return states


def verify_checks(sha, required=(), all_checks=False, ignore=None, timeout=0, on_wait=None):
    """Require the given checks (or all checks, except those matching ignore) to have
    succeeded on sha, waiting up to timeout seconds for pending or missing checks."""
    ignore_re = re.compile(ignore) if ignore else None
    deadline = time.monotonic() + timeout
    while True:
        states = check_states(sha)
        relevant = {n: s for n, s in states.items() if all_checks and not (ignore_re and ignore_re.search(n))}
        relevant.update({n: states.get(n, "missing") for n in required})
        failed = sorted(n for n, s in relevant.items() if s == "failure")
        pending = sorted("%s (%s)" % (n, s) for n, s in relevant.items() if s in ("pending", "missing"))
        errors = []
        if failed:
            errors.append("Checks failed on %s: %s" % (sha[:10], ", ".join(failed)))
        if all_checks and not states:
            errors.append("No checks found on %s" % sha[:10])
        if not errors and not pending:
            print("Checks passed on %s: %s" % (sha[:10], ", ".join(sorted(relevant))))
            return
        if errors or time.monotonic() >= deadline:
            if pending:
                errors.append("Checks not completed on %s%s: %s"
                              % (sha[:10], " after %ds" % timeout if timeout else "", ", ".join(pending)))
            raise Refused(*errors)
        print("Waiting for: " + ", ".join(pending), flush=True)
        time.sleep(20)
        if on_wait:
            on_wait()


# ---- Commands ----------------------------------------------------------------------

def cmd_pr_message(a):
    """Validate PR_TITLE, PR_NUMBER and PR_BODY and print the squash commit message."""
    msg, errors = changelog.build_pr_message(os.environ.get("PR_TITLE"), os.environ.get("PR_NUMBER", ""),
                                             os.environ.get("PR_BODY"))
    if errors:
        raise Refused(*errors)
    summary("### Squash commit message preview\n" + code_block(msg))


def wait_mergeable(number):
    # GitHub computes mergeability asynchronously; null/unknown means not computed yet
    for _ in range(10):
        pr = get_pr(number)
        if pr["mergeable"] is not None and pr["mergeable_state"] != "unknown":
            break
        time.sleep(3)
    if pr["mergeable"] is True:
        return
    if pr["mergeable_state"] == "dirty":
        raise Refused("PR #%s has merge conflicts; update the PR branch first" % number)
    raise Refused("PR #%s is not mergeable (mergeable=%s, state=%s)" % (number, pr["mergeable"], pr["mergeable_state"]))


def cmd_merge_pr(a):
    """Squash-merge a PR into dev/** with a message generated from its changelog block,
    after verifying permissions, mergeability and that all checks passed."""
    try:
        perm = gh_json("collaborators/%s/permission" % a.actor)["permission"]
        if perm not in WRITE_PERMISSIONS:
            raise Refused("%s has '%s' permission; write access required" % (a.actor, perm))
        pr = get_pr(a.pr)
        base, sha = pr["base"]["ref"], pr["head"]["sha"]
        if pr["state"] != "open":
            raise Refused("PR #%s is %s" % (a.pr, pr["state"]))
        counterpart(base, DEV, REL)
        msg, errors = changelog.build_pr_message(pr["title"], a.pr, pr["body"])
        if errors:
            raise Refused(*errors)
        wait_mergeable(a.pr)

        def head_unchanged():
            if get_pr(a.pr)["head"]["sha"] != sha:
                raise Refused("PR #%s was updated while waiting for checks; re-run /merge" % a.pr)

        verify_checks(sha, all_checks=True, ignore=a.ignore_checks, timeout=a.timeout, on_wait=head_unchanged)
        title, _, body = msg.partition("\n\n")
        merged = gh_json("pulls/%s/merge" % a.pr, "-X", "PUT", "-f", "merge_method=squash", "-f", "sha=" + sha,
                         "-f", "commit_title=" + title, "-f", "commit_message=" + body)["sha"]
    except Exception as e:
        reasons = e.errors if isinstance(e, Refused) else ["Unexpected error: %s" % e]
        comment(a.pr, "Merge refused:\n%s\n\nSee %s" % ("\n".join("- " + r for r in reasons), run_url()))
        raise
    report = "Merged as %s:\n%s" % (merged, code_block(msg))
    summary(report)
    comment(a.pr, report)
    output("sha", merged)
    output("base", base)


def cmd_check_commits(a):
    """Validate first-parent commits on a dev branch: each must be a squash merge of a PR,
    created by the merge workflow (or a release-please commit)."""
    if a.range:
        rng = a.range
    elif a.before and a.after and a.before.strip("0"):
        rng = "%s..%s" % (a.before, a.after)
    else:
        rng = "HEAD~1..HEAD"
    errors = []
    for c in git("rev-list", "--first-parent", "--reverse", rng).split():
        msg = git("log", "-1", "--format=%B", c)
        subject = msg.split("\n", 1)[0]
        if changelog.is_release_commit(msg):
            print("%s %s: release commit, skipped" % (c[:10], subject))
            continue
        parents = len(git("rev-list", "--parents", "-n1", c).split()) - 1
        commit_errors = changelog.check_commit_message(msg, parents)
        number = changelog.pr_number_from_subject(subject)
        if number is not None and number not in [pr["number"] for pr in merged_prs(c)]:
            commit_errors.append("commit is not the merge commit of PR #%s" % number)
        print("%s %s: %s" % (c[:10], subject, "FAILED" if commit_errors else "OK"))
        errors += ["%s: %s" % (c[:10], e) for e in commit_errors]
    if errors:
        raise Refused(*errors)


def cmd_override_diff(a):
    """Report changes to the BEGIN_COMMIT_OVERRIDE block of a merged PR (OLD_BODY/NEW_BODY)."""
    old = changelog.extract_override(os.environ.get("OLD_BODY"))
    new = changelog.extract_override(os.environ.get("NEW_BODY"))
    if old == new:
        print("Override block unchanged")
        return
    report = ("> [!WARNING]\n> @%s changed the `BEGIN_COMMIT_OVERRIDE` block of this merged PR. Release-please "
              "will use it instead of the commit message in the next release's changelog.\n\n"
              "Previous override:\n%s\nNew override:\n%s" % (a.actor, code_block(old), code_block(new)))
    summary(report)
    try:
        comment(a.pr, report)
    except RuntimeError as e:  # Read-only token for fork PRs; the failed check and summary remain
        annotate("warning", "Could not comment on PR #%s: %s" % (a.pr, e))
    raise Refused("Changelog override changed on merged PR #%s" % a.pr)


def cmd_scan_overrides(a):
    """Fail if any PR merged since the last tag on ref has a BEGIN_COMMIT_OVERRIDE block."""
    tag = git("describe", "--tags", "--abbrev=0", a.ref)
    print("Scanning %s..%s" % (tag, a.ref))
    errors = []
    for c in git("rev-list", "--first-parent", "%s..%s" % (tag, a.ref)).split():
        for pr in merged_prs(c):
            ov = changelog.extract_override(pr["body"])
            if ov:
                errors.append("PR #%s has a changelog override that replaces the message of commit %s"
                              % (pr["number"], c[:10]))
                summary("### PR #%s overrides commit %s\nCommit message:\n%s\nOverride used by release-please:\n%s"
                        % (pr["number"], c[:10], code_block(git("log", "-1", "--format=%B", c)), code_block(ov)))
    if errors:
        raise Refused(*errors)
    summary("No changelog overrides found in %s..%s" % (tag, a.ref))


def cmd_promote(a):
    """Fast-forward rel/** to the current dev/** head after verifying required checks."""
    dev = a.branch
    rel = counterpart(dev, DEV, REL)
    git("fetch", "-q", "origin", dev, rel)
    head = git("rev-parse", "origin/" + dev)
    sha = run(["git", "rev-parse", "--verify", "-q", (a.sha or head) + "^{commit}"], check=False).stdout.strip()
    if not sha:
        raise Refused("Unknown commit %s" % a.sha)
    errors = []
    # Promoting anything but the current head would make the post-release dev sync fail
    if sha != head:
        errors.append("%s is not the current head of %s (%s)" % (sha, dev, head))
    if not is_ancestor("origin/" + rel, sha):
        errors.append("%s is not an ancestor of %s; cannot fast-forward" % (rel, sha))
    commits = git("log", "--format=%h %s", "origin/%s..%s" % (rel, sha))
    if not commits:
        errors.append("Nothing to promote; %s already contains %s" % (rel, sha))
    try:
        verify_checks(sha, required=a.require)
    except Refused as e:
        errors += e.errors
    summary("### Promote `%s` → `%s` at `%s`\nCommits to be released:\n%s" % (dev, rel, sha[:10], code_block(commits)))
    if errors:
        raise Refused(*errors)
    if a.dry_run:
        summary("Dry run; not pushing")
        return
    git("push", "origin", "%s:refs/heads/%s" % (sha, rel))
    output("rel", rel)


def cmd_sync_dev(a):
    """Fast-forward dev/** to a released rel/** commit; open an issue if dev has moved on."""
    rel = a.branch
    dev = counterpart(rel, REL, DEV)
    git("fetch", "-q", "origin", dev)
    if is_ancestor("origin/" + dev, a.sha):
        git("push", "origin", "%s:refs/heads/%s" % (a.sha, dev))
        summary("Fast-forwarded %s to %s (%s)" % (dev, a.sha, a.tag))
        return
    report = ("## :x: Cannot fast-forward `%s` to `%s` after release %s\n"
              "`%s` contains commits that are not on `%s`:\n%s\n"
              "Release commits that must be brought into `%s` manually:\n%s"
              % (dev, rel, a.tag, dev, rel, code_block(git("log", "--oneline", "%s..origin/%s" % (a.sha, dev))),
                 dev, code_block(git("log", "--oneline", "origin/%s..%s" % (dev, a.sha)))))
    summary(report)
    gh_api("issues", "-f", "title=Release %s: failed to sync %s back to %s" % (a.tag, rel, dev), "-f", "body=" + report)
    raise Refused("%s has moved on since promotion; cannot fast-forward to %s" % (dev, rel))


def main(argv):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, func):
        sp = sub.add_parser(name, help=func.__doc__, description=func.__doc__)
        sp.set_defaults(func=func)
        return sp

    add("pr-message", cmd_pr_message)
    sp = add("merge-pr", cmd_merge_pr)
    sp.add_argument("--pr", required=True)
    sp.add_argument("--actor", required=True)
    sp.add_argument("--ignore-checks", help="regex of check names that may fail or be pending")
    sp.add_argument("--timeout", type=int, default=1800, help="seconds to wait for pending checks")
    sp = add("check-commits", cmd_check_commits)
    sp.add_argument("--range")
    sp.add_argument("--before")
    sp.add_argument("--after")
    sp = add("override-diff", cmd_override_diff)
    sp.add_argument("--pr", required=True)
    sp.add_argument("--actor", required=True)
    sp = add("scan-overrides", cmd_scan_overrides)
    sp.add_argument("--ref", default="HEAD")
    sp = add("promote", cmd_promote)
    sp.add_argument("--branch", required=True)
    sp.add_argument("--sha")
    sp.add_argument("--require", action="append", default=[], help="check that must have succeeded (repeatable)")
    sp.add_argument("--dry-run", action="store_true")
    sp = add("sync-dev", cmd_sync_dev)
    sp.add_argument("--branch", required=True, help="released rel/** branch")
    sp.add_argument("--sha", required=True)
    sp.add_argument("--tag", required=True)

    a = p.parse_args(argv)
    try:
        a.func(a)
    except Refused as e:
        for err in e.errors:
            annotate("error", err)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

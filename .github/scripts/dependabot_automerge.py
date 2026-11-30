#!/usr/bin/env python3
"""Merge only Dependabot workflow action updates with passing PR checks."""

import json
import os
import re
import subprocess
import sys


VERSION = r"(?:[vV]?\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.-]+)?|[0-9a-fA-F]{40})"
ACTION_LINE = re.compile(
    rf"^(?P<prefix>\s*(?:-\s*)?uses:\s*)(?P<quote>['\"]?)"
    rf"(?P<action>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)"
    rf"@(?P<version>{VERSION})(?P=quote)"
    rf"(?:(?P<comment_prefix>\s*#\s*)(?P<comment_version>{VERSION}))?"
    rf"(?P<trailing>\s*)$"
)


def action_change(old, new):
    before, after = ACTION_LINE.fullmatch(old), ACTION_LINE.fullmatch(new)
    if not before or not after:
        return False
    if any(
        before[name] != after[name]
        for name in ("prefix", "quote", "action", "comment_prefix", "trailing")
    ):
        return False
    return before["version"] != after["version"]


def eligible_patch(file):
    if (
        file.get("status") != "modified"
        or not re.fullmatch(r"\.github/workflows/(?:[^/]+/)*[^/]+\.ya?ml", file["filename"])
        or not isinstance(file.get("patch"), str)
    ):
        return False

    removed, added = [], []
    total_removed = total_added = 0

    def valid_block():
        return len(removed) == len(added) and all(
            action_change(old, new) for old, new in zip(removed, added)
        )

    for line in file["patch"].splitlines():
        if line.startswith("-"):
            removed.append(line[1:])
            total_removed += 1
        elif line.startswith("+"):
            added.append(line[1:])
            total_added += 1
        elif line.startswith((" ", "@@", "\\ No newline at end of file")):
            if not valid_block():
                return False
            removed.clear()
            added.clear()
        else:
            return False

    return (
        valid_block()
        and total_removed > 0
        and total_removed == file["deletions"]
        and total_added == file["additions"]
    )


def gh(*args):
    result = subprocess.run(
        ["gh", *args], text=True, capture_output=True, check=False
    )
    if result.returncode:
        raise RuntimeError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def api(path):
    return json.loads(gh("api", path).stdout)


def files_for_pr(repo, number):
    pages = json.loads(
        gh("api", "--paginate", "--slurp", f"repos/{repo}/pulls/{number}/files?per_page=100").stdout
    )
    return [file for page in pages for file in page]


def checks_pass(repo, number, head):
    owner, name = repo.split("/", 1)
    query = """
        query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              commits(last: 1) {
                nodes {
                  commit {
                    oid
                    statusCheckRollup {
                      contexts(first: 100, after: $endCursor) {
                        pageInfo { hasNextPage endCursor }
                        nodes {
                          __typename
                          ... on CheckRun { status conclusion }
                          ... on StatusContext { state }
                        }
                      }
                    }
                  }
                }
              }
            }
          }
        }
    """
    pages = json.loads(gh(
        "api", "graphql", "--paginate", "--slurp",
        "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}",
        "-f", f"query={query}",
    ).stdout)
    checks = []
    for page in pages:
        commit = page["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]
        if commit["oid"] != head or commit["statusCheckRollup"] is None:
            return False
        checks.extend(commit["statusCheckRollup"]["contexts"]["nodes"])
    return bool(checks) and all(
        (check["__typename"] == "CheckRun"
         and check["status"] == "COMPLETED" and check["conclusion"] == "SUCCESS")
        or (check["__typename"] == "StatusContext" and check["state"] == "SUCCESS")
        for check in checks
    )


def eligible_pr(pr):
    return (
        pr["state"] == "open"
        and not pr["draft"]
        and pr["user"]["login"] == "dependabot[bot]"
        and pr["base"]["ref"] in ("development", "main")
    )


def process_pr(repo, number):
    path = f"repos/{repo}/pulls/{number}"
    pr = api(path)
    if not eligible_pr(pr):
        print(f"#{number}: not an eligible Dependabot PR")
        return

    files = files_for_pr(repo, number)
    if (
        not files
        or len(files) >= 3000
        or len(files) != pr["changed_files"]
        or not all(eligible_patch(file) for file in files)
    ):
        print(f"#{number}: changes extend beyond action versions or pinned SHAs")
        return

    if not checks_pass(repo, number, pr["head"]["sha"]):
        print(f"#{number}: checks are missing or not all passing")
        return

    current = api(path)
    if (
        not eligible_pr(current)
        or current["head"]["sha"] != pr["head"]["sha"]
        or current["base"]["ref"] != pr["base"]["ref"]
        or current["base"]["sha"] != pr["base"]["sha"]
    ):
        print(f"#{number}: PR changed while being evaluated; retry later")
        return

    gh(
        "api", "--method", "PUT", f"{path}/merge",
        "-f", f"sha={pr['head']['sha']}", "-f", "merge_method=squash",
    )
    print(f"#{number}: merged")


def main():
    repo = os.environ["GH_REPO"]
    number = os.environ.get("PR_NUMBER")
    if number:
        numbers = [int(number)]
    else:
        pages = json.loads(
            gh("api", "--paginate", "--slurp", f"repos/{repo}/pulls?state=open&per_page=100").stdout
        )
        numbers = [pr["number"] for page in pages for pr in page if eligible_pr(pr)]

    failed = False
    for number in numbers:
        try:
            process_pr(repo, number)
        except (RuntimeError, ValueError, KeyError) as error:
            print(f"#{number}: {error}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())

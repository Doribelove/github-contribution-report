#!/usr/bin/env python3
"""Report public authored GitHub pull requests using authenticated GitHub CLI."""

import argparse
import csv
from datetime import date, datetime, timedelta, timezone
import html
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit


QUERY = """
query ContributionReport($search: String!, $after: String) {
  search(query: $search, type: ISSUE, first: 100, after: $after) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        url title number state isDraft mergedAt updatedAt reviewDecision
        repository { nameWithOwner isFork owner { login } }
      }
    }
  }
}
"""
SEARCH_LIMIT = 1000
STATE_FILTERS = {"open": "OPEN", "merged": "MERGED", "closed": "CLOSED"}


class ReportError(Exception):
    """The API could not supply a complete report."""


def valid_username(value):
    """Reject search qualifiers and other input that is not a GitHub login."""
    if not 1 <= len(value) <= 39 or not re.fullmatch(
        r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", value
    ):
        raise argparse.ArgumentTypeError("expected a GitHub username, not a URL or query")
    return value


def valid_repository(value):
    """Accept one repository name without allowing search-query qualifiers."""
    parts = value.split("/")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError("expected a repository as OWNER/NAME")
    owner, name = parts
    try:
        valid_username(owner)
    except argparse.ArgumentTypeError as exc:
        raise argparse.ArgumentTypeError("expected a repository as OWNER/NAME") from exc
    if not 1 <= len(name) <= 100 or not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in {".", ".."}:
        raise argparse.ArgumentTypeError("expected a repository as OWNER/NAME")
    return value


def valid_date(value):
    """Accept a calendar date without search qualifiers or implicit time zones."""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise argparse.ArgumentTypeError("expected a valid date as YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a valid date as YYYY-MM-DD") from exc
    return value


def fetch_page(gh, search, cursor):
    request = {"query": QUERY, "variables": {"search": search, "after": cursor}}
    try:
        result = subprocess.run(
            [gh, "api", "graphql", "--hostname", "github.com", "--input", "-"],
            input=json.dumps(request).encode("utf-8"), capture_output=True,
            timeout=60, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ReportError("GitHub API request timed out after 60 seconds") from exc
    except OSError as exc:
        raise ReportError("could not execute GitHub CLI; check --gh and installation") from exc
    if result.returncode:
        # Do not echo subprocess output: gh handles credentials and may have debug logging.
        raise ReportError(
            f"gh api failed (exit {result.returncode}); check gh auth status "
            "and GitHub API availability/rate limits"
        )
    try:
        payload = json.loads(result.stdout)
        if payload.get("errors"):
            raise ReportError("GitHub returned GraphQL errors; no partial report was emitted")
        page = payload["data"]["search"]
        count = page["issueCount"]
        info = page["pageInfo"]
        if type(count) is not int or count < 0 or not isinstance(page["nodes"], list):
            raise ValueError("invalid count or nodes")
        if type(info["hasNextPage"]) is not bool:
            raise ValueError("invalid page info")
        if info["endCursor"] is not None and not isinstance(info["endCursor"], str):
            raise ValueError("invalid cursor")
        return page
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ReportError("GitHub returned an invalid API response") from exc


def validate_pr(pr):
    """Fail closed if a page contains inaccessible or unexpected search nodes."""
    try:
        repo = pr["repository"]
        for value in (pr["url"], pr["title"], pr["updatedAt"],
                      repo["nameWithOwner"], repo["owner"]["login"]):
            if not isinstance(value, str):
                raise ValueError("missing string")
        if pr["state"] not in {"OPEN", "CLOSED", "MERGED"}:
            raise ValueError("unknown PR state")
        if type(pr["number"]) is not int or pr["number"] < 1:
            raise ValueError("invalid PR number")
        if type(pr["isDraft"]) is not bool or type(repo["isFork"]) is not bool:
            raise ValueError("invalid boolean")
        if pr["reviewDecision"] not in {None, "APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
            raise ValueError("invalid review decision")
        if pr["mergedAt"] is not None and not isinstance(pr["mergedAt"], str):
            raise ValueError("invalid merged date")
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo["nameWithOwner"]):
            raise ValueError("invalid repository name")
        if repo["nameWithOwner"].split("/")[0].lower() != repo["owner"]["login"].lower():
            raise ValueError("inconsistent repository owner")
        url = urlsplit(pr["url"])
        expected_path = f"/{repo['nameWithOwner']}/pull/{pr['number']}"
        if (url.scheme, url.netloc, url.path, url.query, url.fragment) != (
            "https", "github.com", expected_path, "", ""
        ):
            raise ValueError("unexpected PR URL")
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ReportError("GitHub returned an incomplete or unexpected pull request") from exc


def collect_report(username, gh="gh", include_own=False, state_filter=None, repository=None,
                   updated_since=None, merged_since=None, merged_before=None, excluded_repositories=()):
    username = valid_username(username)
    if state_filter is not None and state_filter not in STATE_FILTERS:
        raise ValueError("state_filter must be open, merged, or closed")
    if repository is not None:
        repository = valid_repository(repository)
    excluded = {valid_repository(name).casefold() for name in excluded_repositories}
    if updated_since is not None:
        updated_since = valid_date(updated_since)
    if merged_since is not None:
        merged_since = valid_date(merged_since)
    if merged_before is not None:
        merged_before = valid_date(merged_before)
    if merged_since or merged_before:
        if state_filter not in (None, "merged"):
            raise ValueError("merge-date filters require --state merged or no --state")
        if merged_since and merged_before and merged_since >= merged_before:
            raise ValueError("--merged-before must be later than --merged-since")
    search = f"is:pr is:public author:{username}"
    if repository:
        search += f" repo:{repository}"
    if updated_since:
        search += f" updated:>={updated_since}T00:00:00+00:00"
    if merged_since or merged_before:
        search += " is:merged"
    if merged_since and merged_before:
        # Repeating the same date qualifier can discard one boundary in search.
        # GitHub date ranges include both whole UTC dates, so use the previous
        # calendar day for our exclusive upper boundary.
        last_day = date.fromisoformat(merged_before) - timedelta(days=1)
        search += f" merged:{merged_since}..{last_day.isoformat()}"
    elif merged_since:
        search += f" merged:>={merged_since}T00:00:00+00:00"
    elif merged_before:
        search += f" merged:<{merged_before}T00:00:00+00:00"
    search += " sort:updated-desc"
    prs, seen_urls, seen_cursors = [], set(), set()
    cursor, expected_count = None, None
    while True:
        page = fetch_page(gh, search, cursor)
        count = page["issueCount"]
        if count > SEARCH_LIMIT:
            raise ReportError(
                f"search matches {count} PRs, exceeding GitHub's 1000-result search cap; "
                "this tool cannot provide a complete report"
            )
        if expected_count is not None and count != expected_count:
            raise ReportError("search results changed during pagination; retry for a complete report")
        expected_count = count
        for pr in page["nodes"]:
            validate_pr(pr)
            if pr["url"] in seen_urls:
                raise ReportError("duplicate PR across search pages; retry for a complete report")
            seen_urls.add(pr["url"])
            prs.append(pr)
        info = page["pageInfo"]
        if not info["hasNextPage"]:
            break
        cursor = info["endCursor"]
        if not page["nodes"] or not cursor or cursor in seen_cursors or len(prs) >= SEARCH_LIMIT:
            raise ReportError("pagination stopped progressing or reached the 1000-result search cap")
        seen_cursors.add(cursor)
    if len(prs) != expected_count:
        raise ReportError("search returned an incomplete result set; retry for a complete report")

    own_count = sum(pr["repository"]["owner"]["login"].lower() == username.lower() for pr in prs)
    selected = []
    for pr in prs:
        own = pr["repository"]["owner"]["login"].lower() == username.lower()
        if pr["repository"]["nameWithOwner"].casefold() in excluded:
            continue
        if (own and not include_own) or (state_filter and pr["state"] != STATE_FILTERS[state_filter]):
            continue
        selected.append(dict(pr, relationship="own" if own else "external"))
    counts = {"total": len(selected), "merged": 0, "open": 0, "closed_unmerged": 0, "draft": 0}
    for pr in selected:
        counts[{"MERGED": "merged", "OPEN": "open", "CLOSED": "closed_unmerged"}[pr["state"]]] += 1
        counts["draft"] += pr["state"] == "OPEN" and pr["isDraft"]
    return {
        "username": username,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scope": ("public, including own repositories" if include_own else "public, external repositories")
        + (f"; repository: {repository}" if repository else "")
        + ("; excluded repositories: " + ", ".join(sorted(excluded)) if excluded else "")
        + (f"; updated since: {updated_since} (inclusive, UTC)" if updated_since else "")
        + (f"; merged since: {merged_since} (inclusive, UTC)" if merged_since else "")
        + (f"; merged before: {merged_before} (exclusive, UTC)" if merged_before else "")
        + (f"; state: {state_filter}" if state_filter else ""),
        "search_query": search,
        "public_authored_total": len(prs),
        "own_repository_total": own_count,
        "counts": counts,
        "pull_requests": selected,
    }


def markdown_text(value):
    text = html.escape(str(value), quote=False)
    text = " ".join(text.split())
    return re.sub(r"([\\`*{}_\[\]()|~])", r"\\\1", text)


def to_markdown(report):
    counts = report["counts"]
    lines = [
        f"# GitHub contribution report: {report['username']}", "",
        f"Generated: {report['generated_at']}", "",
        f"Scope: {report['scope']}.", "",
        f"Merged: **{counts['merged']}** · Open: **{counts['open']}** "
        f"(draft: {counts['draft']}) · Closed without merge: **{counts['closed_unmerged']}**.", "",
        "External means the destination repository is owned by another account or organization; "
        "it does not imply project independence or maintainer endorsement.", "",
        "| Pull request | Title | State | Review | Relationship | Destination is fork | Updated | Merged |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for pr in report["pull_requests"]:
        label = markdown_text(f"{pr['repository']['nameWithOwner']}#{pr['number']}")
        # Canonical GitHub URLs were checked before rendering. Angle brackets protect spaces/parentheses.
        link = f"[{label}](<{pr['url']}>)"
        values = [pr["title"], "DRAFT" if pr["isDraft"] and pr["state"] == "OPEN" else pr["state"],
                  pr["reviewDecision"] or "—", pr["relationship"], str(pr["repository"]["isFork"]).lower(),
                  pr["updatedAt"], pr["mergedAt"] or "—"]
        lines.append("| " + " | ".join([link] + [markdown_text(value) for value in values]) + " |")
    if not report["pull_requests"]:
        lines.extend(["", "No matching public pull requests."])
    return "\n".join(lines) + "\n"


def spreadsheet_text(value):
    """Keep formula-like metadata as text when a CSV is opened in a spreadsheet."""
    text = str(value)
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


def to_csv(report):
    """Export selected PRs as UTF-8-compatible, consistently ordered CSV rows."""
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["repository", "number", "title", "url", "state", "is_draft",
                     "review_decision", "relationship", "destination_is_fork",
                     "updated_at", "merged_at"])
    for pr in report["pull_requests"]:
        values = [pr["repository"]["nameWithOwner"], pr["number"], pr["title"], pr["url"],
                  pr["state"], str(pr["isDraft"]).lower(), pr["reviewDecision"] or "",
                  pr["relationship"], str(pr["repository"]["isFork"]).lower(),
                  pr["updatedAt"], pr["mergedAt"] or ""]
        writer.writerow([spreadsheet_text(value) for value in values])
    return output.getvalue()


def write_output(text, path=None):
    """Write UTF-8 to stdout, or replace a file after its complete write succeeds."""
    if path is not None:
        temporary = None
        try:
            destination = Path(path)
            try:
                mode = destination.lstat().st_mode
            except FileNotFoundError:
                pass  # Creating a new regular file is allowed.
            else:
                if stat.S_ISLNK(mode):
                    raise ReportError("output path is a symbolic link; choose a regular file")
                if not stat.S_ISREG(mode):
                    raise ReportError("could not save output; destination is not a regular file")
            data = text.encode("utf-8")
            # A sibling temporary file keeps replacement on the same filesystem.
            # Close it before replacing so this also works on Windows.
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=destination.parent, prefix=".contribution-report-",
                suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            os.replace(temporary, destination)
        except (OSError, UnicodeError) as exc:
            raise ReportError("could not save output; check the destination directory and permissions") from exc
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as exc:
                    raise ReportError("could not remove temporary output file; check directory permissions") from exc
        return
    try:
        buffer = getattr(sys.stdout, "buffer", None)
        stream = buffer if buffer is not None else sys.stdout
        # Text-only streams, such as StringIO, already preserve Unicode.
        stream.write(text.encode("utf-8") if buffer is not None else text)
        # Detect buffered failures here instead of during interpreter shutdown.
        stream.flush()
    except (OSError, UnicodeError) as exc:
        # Python retries buffered stdout at shutdown. Redirect its descriptor so
        # a failed pipe/destination cannot cause a second error or exit code 120.
        try:
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        except (AttributeError, OSError, ValueError):
            pass  # In-memory/caller-provided streams may have no descriptor.
        raise ReportError("could not write output to stdout; check the pipe or redirected destination") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username", type=valid_username)
    parser.add_argument("--gh", default="gh", help="GitHub CLI executable (default: gh)")
    parser.add_argument("--include-own", action="store_true", help="include PRs to repositories owned by the author")
    parser.add_argument("--repo", type=valid_repository, help="limit search to one repository (OWNER/NAME)")
    parser.add_argument("--exclude-repo", type=valid_repository, metavar="OWNER/NAME", action="append",
                        default=[], help="omit a repository from the selected rows (repeatable)")
    parser.add_argument("--updated-since", type=valid_date, metavar="YYYY-MM-DD",
                        help="search PRs last updated on or after this date at midnight UTC")
    parser.add_argument("--merged-since", type=valid_date, metavar="YYYY-MM-DD",
                        help="search PRs merged on or after this date at midnight UTC")
    parser.add_argument("--merged-before", type=valid_date, metavar="YYYY-MM-DD",
                        help="search PRs merged before this date at midnight UTC (exclusive)")
    parser.add_argument("--state", choices=STATE_FILTERS, help="show only open, merged, or closed-unmerged PRs")
    parser.add_argument("--format", choices=("markdown", "json", "csv"), default="markdown")
    parser.add_argument("--output", metavar="PATH", help="save UTF-8 output, replacing the file only after success")
    args = parser.parse_args(argv)
    try:
        report = collect_report(args.username, args.gh, args.include_own, args.state, args.repo,
                                updated_since=args.updated_since, merged_since=args.merged_since,
                                merged_before=args.merged_before, excluded_repositories=args.exclude_repo)
    except ValueError as exc:
        parser.error(str(exc))
    except ReportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.format == "json":
        output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    elif args.format == "csv":
        output = to_csv(report)
    else:
        output = to_markdown(report)
    try:
        write_output(output, args.output)
    except ReportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

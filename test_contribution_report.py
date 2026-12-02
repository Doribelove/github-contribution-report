import argparse
import csv
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

import contribution_report as report


def pr(number=1, owner="upstream", repo="project", state="OPEN", draft=False, title="Fix behavior"):
    return {
        "url": f"https://github.com/{owner}/{repo}/pull/{number}",
        "title": title, "number": number, "state": state, "isDraft": draft,
        "mergedAt": "2026-09-15T00:00:00Z" if state == "MERGED" else None,
        "updatedAt": "2026-09-15T00:00:00Z", "reviewDecision": None,
        "repository": {"nameWithOwner": f"{owner}/{repo}", "isFork": False, "owner": {"login": owner}},
    }


def response(nodes, count=None, more=False, cursor=None):
    payload = {"data": {"search": {
        "nodes": nodes, "issueCount": len(nodes) if count is None else count,
        "pageInfo": {"hasNextPage": more, "endCursor": cursor},
    }}}
    return subprocess.CompletedProcess([], 0, json.dumps(payload), "")


class ReportTests(unittest.TestCase):
    def test_cli_exports_utf8_with_legacy_stdout_encoding(self):
        title = "修复导航 🚀"
        page = json.loads(response([pr(title=title)]).stdout)["data"]["search"]
        for encoding in ["ascii", "cp1252"]:
            for output_format in ["json", "markdown", "csv"]:
                with self.subTest(encoding=encoding, format=output_format):
                    script = (
                        "from unittest.mock import patch\n"
                        "import contribution_report as report\n"
                        f"with patch('contribution_report.fetch_page', return_value={page!r}):\n"
                        f"    raise SystemExit(report.main(['Doribelove', '--format', {output_format!r}]))\n"
                    )
                    result = subprocess.run(
                        [sys.executable, "-c", script], capture_output=True,
                        env=dict(os.environ, PYTHONIOENCODING=encoding), check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
                    output = result.stdout.decode("utf-8")
                    self.assertIn(title, output)
                    if output_format == "json":
                        self.assertEqual(json.loads(output)["pull_requests"][0]["title"], title)

    def test_utf8_pr_titles_on_non_utf8_hosts(self):
        title = "修复缓存 🚀"
        payload = json.loads(response([pr(title=title)]).stdout)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # Substitute a local process that writes the same UTF-8 bytes as gh.
        command = [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({data!r})"]
        run_process = subprocess.run

        def run_gh(args, **kwargs):
            if kwargs.get("text") and not kwargs.get("encoding"):
                kwargs["encoding"] = "cp1252"
            return run_process(command, **kwargs)

        with patch("contribution_report.subprocess.run", side_effect=run_gh):
            result = report.collect_report("Doribelove")
        self.assertEqual(result["pull_requests"][0]["title"], title)

    @patch("contribution_report.subprocess.run")
    def test_pagination_uses_cursor_and_fixed_public_host(self, run):
        run.side_effect = [response([pr(1)], 2, True, "cursor-1"), response([pr(2)], 2)]
        result = report.collect_report("Doribelove", gh="/opt/custom gh")
        self.assertEqual(result["counts"]["total"], 2)
        self.assertEqual(len(run.call_args_list), 2)
        first, second = run.call_args_list
        self.assertEqual(first.args[0], ["/opt/custom gh", "api", "graphql", "--hostname", "github.com", "--input", "-"])
        self.assertEqual(json.loads(first.kwargs["input"])["variables"], {
            "search": "is:pr is:public author:Doribelove sort:updated-desc", "after": None,
        })
        self.assertEqual(json.loads(second.kwargs["input"])["variables"]["after"], "cursor-1")
        self.assertNotIn("shell", first.kwargs)

    @patch("contribution_report.subprocess.run")
    def test_counts_distinguish_closed_merged_drafts_and_own_repos(self, run):
        nodes = [pr(1, state="MERGED"), pr(2, state="CLOSED"), pr(3, draft=True),
                 pr(4, owner="doribelove", state="MERGED")]
        run.return_value = response(nodes)
        result = report.collect_report("Doribelove")
        self.assertEqual(result["counts"], {"total": 3, "merged": 1, "open": 1, "closed_unmerged": 1, "draft": 1})
        self.assertEqual(result["public_authored_total"], 4)
        self.assertEqual(result["own_repository_total"], 1)
        self.assertTrue(all(item["relationship"] == "external" for item in result["pull_requests"]))
        included = report.collect_report("Doribelove", include_own=True)
        self.assertEqual(included["counts"]["merged"], 2)
        self.assertEqual(included["pull_requests"][-1]["relationship"], "own")

    @patch("contribution_report.subprocess.run")
    def test_other_owners_fork_is_external_and_retains_fork_flag(self, run):
        node = pr()
        node["repository"]["isFork"] = True
        run.return_value = response([node])
        result = report.collect_report("Doribelove")
        self.assertTrue(result["pull_requests"][0]["repository"]["isFork"])
        self.assertEqual(result["pull_requests"][0]["relationship"], "external")

    @patch("contribution_report.subprocess.run")
    def test_state_filter_keeps_counts_and_rows_in_the_same_scope(self, run):
        run.return_value = response([pr(1, state="MERGED"), pr(2, state="CLOSED"),
                                     pr(3, draft=True), pr(4, owner="doribelove", state="MERGED")])
        merged = report.collect_report("Doribelove", state_filter="merged")
        self.assertEqual(merged["counts"], {"total": 1, "merged": 1, "open": 0,
                                             "closed_unmerged": 0, "draft": 0})
        self.assertEqual([item["number"] for item in merged["pull_requests"]], [1])
        self.assertEqual(merged["public_authored_total"], 4)
        self.assertEqual(merged["own_repository_total"], 1)
        self.assertIn("state: merged", merged["scope"])
        self.assertEqual([item["number"] for item in report.collect_report(
            "Doribelove", include_own=True, state_filter="merged")["pull_requests"]], [1, 4])
        self.assertEqual(report.collect_report("Doribelove", state_filter="open")["counts"]["draft"], 1)
        self.assertEqual(report.collect_report("Doribelove", state_filter="closed")["counts"]["closed_unmerged"], 1)

    @patch("contribution_report.subprocess.run")
    def test_excluded_repositories_filter_selected_rows_across_pages(self, run):
        run.side_effect = [
            response([pr(1, owner="Dori", repo="Camera"), pr(2, owner="other", repo="camera")],
                     count=4, more=True, cursor="next"),
            response([pr(3, owner="upstream", repo="retired"), pr(4, owner="Dori", repo="active")],
                     count=4),
        ]
        with redirect_stdout(io.StringIO()) as output:
            status = report.main(["Dori", "--include-own", "--exclude-repo", "dori/CAMERA",
                                  "--exclude-repo", "upstream/retired", "--format", "json"])
        self.assertEqual(status, 0)
        result = json.loads(output.getvalue())
        self.assertEqual([pr["number"] for pr in result["pull_requests"]], [2, 4])
        self.assertEqual(result["counts"]["open"], 2)
        self.assertEqual((result["public_authored_total"], result["own_repository_total"]), (4, 2))

    @patch("contribution_report.subprocess.run")
    def test_invalid_exclusion_fails_before_fetching(self, run):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            report.main(["Dori", "--exclude-repo", "missing-owner"])
        self.assertEqual(error.exception.code, 2)
        run.assert_not_called()

    @patch("contribution_report.subprocess.run")
    def test_repository_filter_narrows_search_and_report_scope(self, run):
        run.return_value = response([pr(owner="pydata", repo="sparse", state="MERGED")])
        result = report.collect_report("Doribelove", repository="pydata/sparse")
        search = json.loads(run.call_args.kwargs["input"])["variables"]["search"]
        self.assertEqual(search, "is:pr is:public author:Doribelove repo:pydata/sparse sort:updated-desc")
        self.assertEqual(result["public_authored_total"], 1)
        self.assertEqual(result["counts"]["merged"], 1)
        self.assertIn("repository: pydata/sparse", result["scope"])

        run.return_value = response([pr(owner="Doribelove", repo="github-contribution-report")])
        own = report.collect_report("Doribelove", repository="Doribelove/github-contribution-report")
        self.assertEqual(own["public_authored_total"], 1)
        self.assertEqual(own["own_repository_total"], 1)
        self.assertEqual(own["counts"]["total"], 0)
        self.assertEqual(report.collect_report("Doribelove", include_own=True,
                                               repository="Doribelove/github-contribution-report")["counts"]["total"], 1)

    @patch("contribution_report.subprocess.run")
    def test_updated_since_survives_pagination_and_preserves_scope_counts(self, run):
        run.side_effect = [
            response([pr(1, state="MERGED"), pr(2, owner="Doribelove")], 3, True, "next"),
            response([pr(3)], 3),
        ]
        result = report.collect_report("Doribelove", state_filter="merged", updated_since="2026-09-15")
        self.assertEqual(result["public_authored_total"], 3)
        self.assertEqual(result["own_repository_total"], 1)
        self.assertEqual(result["counts"], {"total": 1, "merged": 1, "open": 0,
                                             "closed_unmerged": 0, "draft": 0})
        self.assertEqual([item["number"] for item in result["pull_requests"]], [1])
        for call in run.call_args_list:
            variables = json.loads(call.kwargs["input"])["variables"]
            self.assertEqual(variables["search"],
                             "is:pr is:public author:Doribelove updated:>=2026-09-15T00:00:00+00:00 sort:updated-desc")
        self.assertEqual(json.loads(run.call_args.kwargs["input"])["variables"]["after"], "next")
        self.assertIn("updated since: 2026-09-15 (inclusive, UTC)", report.to_markdown(result))

    @patch("contribution_report.subprocess.run")
    def test_updated_since_combines_with_repository_and_cli_options(self, run):
        run.return_value = response([pr(owner="Doribelove", repo="project", state="MERGED")])
        output = io.StringIO()
        with redirect_stdout(output):
            code = report.main(["Doribelove", "--updated-since", "2026-09-15",
                                "--repo", "Doribelove/project", "--state", "merged",
                                "--include-own", "--format", "json"])
        self.assertEqual(code, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["counts"]["merged"], 1)
        self.assertEqual(result["own_repository_total"], 1)
        self.assertIn("repository: Doribelove/project", result["scope"])
        self.assertIn("updated since: 2026-09-15 (inclusive, UTC)", result["scope"])
        self.assertEqual(json.loads(run.call_args.kwargs["input"])["variables"]["search"],
                         "is:pr is:public author:Doribelove repo:Doribelove/project updated:>=2026-09-15T00:00:00+00:00 sort:updated-desc")

    @patch("contribution_report.subprocess.run", return_value=response([]))
    def test_updated_since_empty_search_is_valid(self, run):
        result = report.collect_report("Doribelove", updated_since="2099-01-01")
        self.assertEqual(result["public_authored_total"], 0)
        self.assertEqual(result["counts"]["total"], 0)
        self.assertIn("No matching public pull requests.", report.to_markdown(result))

    def test_valid_dates_include_leap_days(self):
        for value in ["2024-02-29", "2000-02-29", "2026-12-31"]:
            with self.subTest(value=value):
                self.assertEqual(report.valid_date(value), value)

    @patch("contribution_report.subprocess.run")
    def test_merge_window_is_applied_to_every_search_page(self, run):
        run.side_effect = [
            response([pr(1, state="MERGED")], 2, True, "next"),
            response([pr(2, owner="Doribelove", state="MERGED")], 2),
        ]
        result = report.collect_report("Doribelove", merged_since="2026-09-01",
                                       merged_before="2026-10-01")
        self.assertEqual(result["counts"]["merged"], 1)
        self.assertEqual(result["public_authored_total"], 2)
        self.assertEqual(result["own_repository_total"], 1)
        for call in run.call_args_list:
            self.assertEqual(json.loads(call.kwargs["input"])["variables"]["search"],
                             "is:pr is:public author:Doribelove is:merged "
                             "merged:2026-09-01..2026-09-30 sort:updated-desc")
        self.assertIn("merged since: 2026-09-01 (inclusive, UTC)", result["scope"])
        self.assertIn("merged before: 2026-10-01 (exclusive, UTC)", result["scope"])

    @patch("contribution_report.subprocess.run", return_value=response([]))
    def test_cli_merge_window_combines_with_other_filters(self, run):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(report.main([
                "Doribelove", "--repo", "pydata/sparse", "--include-own",
                "--updated-since", "2026-11-01", "--merged-since", "2026-11-13",
                "--merged-before", "2026-11-14", "--state", "merged", "--format", "json",
            ]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["counts"]["total"], 0)
        self.assertEqual(result["search_query"],
                         "is:pr is:public author:Doribelove repo:pydata/sparse "
                         "updated:>=2026-11-01T00:00:00+00:00 is:merged "
                         "merged:2026-11-13..2026-11-13 sort:updated-desc")

    @patch("contribution_report.subprocess.run", return_value=response([]))
    def test_merge_window_upper_boundary_handles_leap_days(self, run):
        result = report.collect_report("Doribelove", merged_since="2024-02-01",
                                       merged_before="2024-03-01")
        self.assertIn("merged:2024-02-01..2024-02-29", result["search_query"])
        self.assertEqual(sum(word.startswith("merged:") for word in result["search_query"].split()), 1)

    @patch("contribution_report.subprocess.run", return_value=response([]))
    def test_one_sided_merge_windows(self, run):
        for option, token in [("merged_since", ">="), ("merged_before", "<")]:
            result = report.collect_report("Doribelove", **{option: "2026-11-01"})
            self.assertIn(f"is:merged merged:{token}2026-11-01T00:00:00+00:00", result["search_query"])

    @patch("contribution_report.subprocess.run")
    def test_invalid_merge_windows_fail_before_api_call(self, run):
        for options in [
            {"merged_since": "2026-11-01", "merged_before": "2026-11-01"},
            {"merged_since": "2026-11-02", "merged_before": "2026-11-01"},
            {"merged_since": "2026-11-01", "state_filter": "open"},
            {"merged_before": "2026-11-01", "state_filter": "closed"},
        ]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                report.collect_report("Doribelove", **options)
        for option in ["merged_since", "merged_before"]:
            with self.assertRaises(argparse.ArgumentTypeError):
                report.collect_report("Doribelove", **{option: "2026-02-29"})
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            with self.assertRaises(SystemExit) as result:
                report.main(["Doribelove", "--merged-since", "2026-11-01", "--state", "open"])
        self.assertEqual(result.exception.code, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("merge-date filters require", errors.getvalue())
        run.assert_not_called()

    @patch("contribution_report.subprocess.run")
    def test_invalid_dates_never_reach_subprocess(self, run):
        for value in ["", "2026-02-29", "1900-02-29", "2026-04-31", "2026-13-01",
                      "0000-01-01", "2026-1-01", "20260101", "2026-W01-1",
                      "2026-11-01T00:00:00Z", "2026-11-01 is:private", " 2026-11-01"]:
            with self.subTest(value=value):
                with self.assertRaises(argparse.ArgumentTypeError):
                    report.collect_report("Doribelove", updated_since=value)
        run.assert_not_called()

    @patch("contribution_report.subprocess.run")
    def test_invalid_cli_date_returns_argument_error_without_output(self, run):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors), self.assertRaises(SystemExit) as error:
            report.main(["Doribelove", "--updated-since", "2026-02-29"])
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("expected a valid date as YYYY-MM-DD", errors.getvalue())
        run.assert_not_called()

    @patch("contribution_report.subprocess.run", return_value=response([]))
    def test_empty_result_is_successful_report(self, run):
        result = report.collect_report("no-matches")
        self.assertEqual(result["counts"]["total"], 0)
        self.assertIn("No matching public pull requests.", report.to_markdown(result))

    @patch("contribution_report.subprocess.run", return_value=response([], 1001))
    def test_search_cap_fails_before_reporting_partial_data(self, run):
        with self.assertRaisesRegex(report.ReportError, "1000-result search cap"):
            report.collect_report("Doribelove")

    @patch("contribution_report.subprocess.run")
    def test_exact_search_cap_with_complete_pages_succeeds(self, run):
        run.side_effect = [
            response([pr(n) for n in range(start, start + 100)], 1000,
                     more=start < 901, cursor=f"cursor-{start}")
            for start in range(1, 1001, 100)
        ]
        result = report.collect_report("Doribelove")
        self.assertEqual(result["counts"]["total"], 1000)
        self.assertEqual(run.call_count, 10)

    @patch("contribution_report.subprocess.run")
    def test_incomplete_and_unstable_pages_fail(self, run):
        scenarios = {
            "missing PR": [response([pr(1)], 2)],
            "count changed": [response([pr(1)], 2, True, "c1"), response([pr(2)], 3)],
            "duplicate PR": [response([pr(1)], 2, True, "c1"), response([pr(1)], 2)],
            "missing cursor": [response([pr(1)], 2, True)],
            "repeated cursor": [response([pr(1)], 3, True, "c1"), response([pr(2)], 3, True, "c1")],
            "empty next page": [response([], 1, True, "c1")],
        }
        for name, pages in scenarios.items():
            with self.subTest(name=name):
                run.side_effect = pages
                with self.assertRaises(report.ReportError):
                    report.collect_report("Doribelove")

    @patch("contribution_report.subprocess.run")
    def test_transport_failures_and_invalid_responses(self, run):
        failures = [
            subprocess.CompletedProcess([], 1, "PRIVATE DEBUG VALUE", "PRIVATE DEBUG VALUE"),
            subprocess.CompletedProcess([], 0, '{"errors":[{"message":"bad query"}]}', ""),
            subprocess.CompletedProcess([], 0, '{"data":null}', ""),
            subprocess.CompletedProcess([], 0, 'not JSON', ""),
            subprocess.CompletedProcess([], 0, '[]', ""),
            response([None]),
            response([{}]),
        ]
        for item in failures:
            with self.subTest(response=item.stdout):
                run.return_value = item
                with self.assertRaises(report.ReportError) as error:
                    report.collect_report("Doribelove")
                self.assertNotIn("PRIVATE DEBUG VALUE", str(error.exception))

    @patch("contribution_report.subprocess.run")
    def test_missing_cli_and_timeout_have_actionable_errors(self, run):
        for error, message in [(FileNotFoundError(), "could not execute"),
                               (subprocess.TimeoutExpired("gh", 60), "timed out")]:
            with self.subTest(error=error):
                run.side_effect = error
                with self.assertRaisesRegex(report.ReportError, message):
                    report.collect_report("Doribelove")

    @patch("contribution_report.subprocess.run")
    def test_unsafe_username_never_reaches_subprocess(self, run):
        for username in ["", "https://github.com/user", "user is:private", "-user", "user--name", "x" * 40, "$(id)"]:
            with self.subTest(username=username):
                with self.assertRaises(argparse.ArgumentTypeError):
                    report.collect_report(username)
        run.assert_not_called()

    @patch("contribution_report.subprocess.run")
    def test_invalid_repository_never_reaches_subprocess(self, run):
        for repository in ["", "pydata", "pydata/", "-pydata/sparse", "pydata/..",
                           "pydata/sparse is:private", "https://github.com/pydata/sparse",
                           "pydata/sparse/extra", "pydata/$(id)"]:
            with self.subTest(repository=repository):
                with self.assertRaises(argparse.ArgumentTypeError):
                    report.collect_report("Doribelove", repository=repository)
        run.assert_not_called()

    @patch("contribution_report.subprocess.run")
    def test_markdown_title_is_escaped_without_injecting_table_or_html(self, run):
        title = "[click](https://evil.test) | <script>\n**text** `code` " + chr(92)
        run.return_value = response([pr(title=title)])
        output = report.to_markdown(report.collect_report("Doribelove"))
        self.assertIn(r"\[click\]\(https://evil.test\) \| &lt;script&gt;", output)
        self.assertNotIn("<script>", output)
        self.assertIn(r"\*\*text\*\* \`code\`", output)
        self.assertEqual(len([line for line in output.splitlines() if line.startswith("| ")]), 3)

    @patch("contribution_report.subprocess.run")
    def test_markdown_titles_preserve_literal_strikethrough_markers(self, run):
        cases = [
            ("Keep ~~literal~~ text", r"Keep \~\~literal\~\~ text"),
            ("Use ~alias~ literally", r"Use \~alias\~ literally"),
            (r"Preserve \~~marker~~", r"Preserve \\\~\~marker\~\~"),
        ]
        for title, escaped in cases:
            with self.subTest(title=title):
                run.return_value = response([pr(title=title)])
                output = report.to_markdown(report.collect_report("Doribelove"))
                self.assertIn(f"| {escaped} | OPEN |", output)

    @patch("contribution_report.subprocess.run")
    def test_cli_json_preserves_literal_strikethrough_markers(self, run):
        title = r"Keep ~~literal~~ and ~alias~ plus \~~marker~~"
        run.return_value = response([pr(title=title)])
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(report.main(["Doribelove", "--format", "json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["pull_requests"][0]["title"], title)

    @patch("contribution_report.subprocess.run")
    def test_noncanonical_or_unsafe_links_are_rejected(self, run):
        for url in ["javascript:alert(1)", "https://evil.test/upstream/project/pull/1", "https://github.com/upstream/project/pull/1?x=y"]:
            node = pr()
            node["url"] = url
            run.return_value = response([node])
            with self.subTest(url=url), self.assertRaises(report.ReportError):
                report.collect_report("Doribelove")

    @patch("contribution_report.subprocess.run", return_value=response([pr()]))
    def test_cli_json_is_machine_readable(self, run):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(report.main(["Doribelove", "--format", "json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["counts"]["open"], 1)

    @patch("contribution_report.subprocess.run")
    def test_csv_quotes_and_preserves_metadata(self, run):
        title = '修复 "navigation", then\nrun tests 🚀'
        node = pr(title=title, state="MERGED")
        node["reviewDecision"] = "APPROVED"
        node["repository"]["isFork"] = True
        run.return_value = response([node, pr(2, owner="Doribelove")])
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(report.main(["Doribelove", "--format", "csv"]), 0)
        rows = list(csv.DictReader(io.StringIO(output.getvalue(), newline="")))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], {
            "repository": "upstream/project", "number": "1", "title": title,
            "url": node["url"], "state": "MERGED", "is_draft": "false",
            "review_decision": "APPROVED", "relationship": "external",
            "destination_is_fork": "true", "updated_at": node["updatedAt"],
            "merged_at": node["mergedAt"],
        })

    @patch("contribution_report.subprocess.run")
    def test_csv_formula_like_titles_are_exported_as_text(self, run):
        titles = ["=1+1", "+SUM(A1:A2)", "-1+2", "@SUM(1)", "  =1", "\tvalue",
                  "\rvalue", "\nvalue", "\u2003=1"]
        run.return_value = response([pr(n, title=title) for n, title in enumerate(titles, 1)])
        snapshot = report.collect_report("Doribelove")
        rows = list(csv.DictReader(io.StringIO(report.to_csv(snapshot), newline="")))
        self.assertEqual([r["title"] for r in rows], ["'" + title for title in titles])
        self.assertEqual([r["title"] for r in snapshot["pull_requests"]], titles)

    @patch("contribution_report.subprocess.run", return_value=response([pr(draft=True)]))
    def test_csv_empty_filter_has_header_and_no_rows(self, run):
        snapshot = report.collect_report("Doribelove", state_filter="merged")
        output = report.to_csv(snapshot)
        reader = csv.DictReader(io.StringIO(output))
        self.assertEqual(len(reader.fieldnames), 11)
        self.assertEqual(list(reader), [])
        draft = list(csv.DictReader(io.StringIO(report.to_csv(report.collect_report("Doribelove")))))[0]
        self.assertEqual(draft["is_draft"], "true")
        self.assertEqual(draft["review_decision"], "")
        self.assertEqual(draft["merged_at"], "")

    @patch("contribution_report.subprocess.run", return_value=response([], 1001))
    def test_csv_api_failure_does_not_emit_header(self, run):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(["Doribelove", "--format", "csv"]), 1)
        self.assertEqual(output.getvalue(), "")

    @patch("contribution_report.subprocess.run", return_value=response([pr(state="OPEN")]))
    def test_cli_state_filter_can_return_an_empty_report(self, run):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(report.main(["Doribelove", "--state", "merged", "--format", "json"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["counts"]["total"], 0)
        self.assertEqual(result["public_authored_total"], 1)
        self.assertEqual(result["pull_requests"], [])

    @patch("contribution_report.subprocess.run", return_value=response([], 1001))
    def test_cli_failure_leaves_stdout_empty(self, run):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(report.main(["Doribelove"]), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("1000-result search cap", errors.getvalue())


if __name__ == "__main__":
    unittest.main()

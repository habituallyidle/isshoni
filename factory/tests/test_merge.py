import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_factory
from test_factory import BRANCH_RULE, ROOT, RULESET, FakeTime, WT, FakeRun, factory, invoke, protection, repo_answers, task_entry
from test_health import DISPATCHER, NOW, Harness, check, iso, pic, row

SHA = "sha-1"
GREEN = [{"name": "test", "bucket": "pass"}]
SESSION = "dispatcher-repo"
NO_CHECKS = (1, "", "no checks reported")
RULES_REQUIRE = {BRANCH_RULE: (0, protection(contexts=["ci"]), "")}
RULES_NONE = {BRANCH_RULE: (0, protection(), ""), RULESET: (0, "[]", "")}
NO_CI = ("no check is reported on it and main requires no status check, so the factory does not merge it: "
         "merge it by hand, or add a required check to main")
CHECKS_TO_COME = "no checks reported on its head, and main requires a status check: nothing has started them on this head"
COMMENTS = "repos/{owner}/{repo}/issues/%d/comments"
EVENTS = "repos/{owner}/{repo}/issues/%d/events"
REVIEWS = "repos/{owner}/{repo}/pulls/%d/reviews"
AUTHOR = {"login": "andrei", "is_bot": False}


def pr(n, base="main", draft=False, fork=False, sha=SHA, author=AUTHOR):
    return {"number": n, "url": f"https://x/pull/{n}", "isDraft": draft, "headRefName": f"worktree-t{n}",
            "headRefOid": sha, "baseRefName": base, "isCrossRepository": fork, "author": author}


RECORDED = {("git", "config", "--get-regexp"): (0, "branch.worktree-t1.factorypr 1\n", "")}  # task t1 recorded #1


def namesake(**kw):
    """Another pull request (#2), by the same author, on the head branch of task t1, whose recorded pull request is #1."""
    return dict(pr(2, **kw), headRefName="worktree-t1")


def stacked_base(n=1):
    """What GitHub says about the base pull request #n: open when the tasks are read, merged after that."""
    def state(word):
        return (0, json.dumps([{"state": word, "url": f"https://x/pull/{n}", "headRefOid": SHA, "baseRefName": "main"}]), "")
    return {("gh", "pr", "list", "--head", f"worktree-t{n}"): [state("OPEN"), state("MERGED")]}


def raw(x):
    return x if isinstance(x, tuple) else (0, json.dumps(x), "")


def per(value, n):
    return value[n] if isinstance(value, dict) else value


def comment(body="lgtm", at=NOW - 60, login="andrei", n=1, type="User"):
    return {"body": body, "created_at": iso(at), "html_url": f"https://x/pull/{n}#c{at}",
            "user": {"login": login, "type": type}}


def event(name, at):
    """A draft-flag event of the issue: `ready_for_review` or `convert_to_draft`."""
    return {"event": name, "created_at": iso(at)}


def review(state="APPROVED", at=NOW - 60, login="dev", sha=SHA, n=1, type="User"):
    return {"state": state, "submitted_at": iso(at), "commit_id": sha, "html_url": f"https://x/pull/{n}#r{at}",
            "user": {"login": login, "type": type}}


class World(Harness):
    """Open pull requests, one task per head branch, in a faked `gh`."""


    def world(self, prs, *, checks=GREEN, mergeable="MERGEABLE", state="handed-over", tasks=None, local=SHA,
              extra=None, seed_tasks=True):
        slugs = [f"t{p['number']}" for p in prs if not p["isCrossRepository"]] if tasks is None else tasks
        states = {s: (state[s] if isinstance(state, dict) else state) for s in slugs}
        if seed_tasks:
            self.seed("tasks", [{"repo": ROOT, "slug": s, "state": st, "ts": iso(NOW - 3600)} for s, st in states.items()])
        answers = {
            ("git", "status"): (0, "", ""), ("git", "rev-list"): (0, "0\t1\n", ""), ("git", "fetch"): (0, "", ""),
            ("git", "merge-base", "--is-ancestor"): lambda: (1, "", "") if self.tip_moved_in_last_fetch() else (0, "", ""),
            ("git", "log"): (0, f"{NOW} {local}\n", ""),
            ("gh", "pr", "list", "--state", "open"): (0, json.dumps(prs), ""),
            ("gh", "pr", "edit"): (0, "", ""), ("gh", "pr", "ready"): (0, "", ""), ("gh", "pr", "merge"): (0, "", ""),
            ("gh", "api", "-H", factory.STACKS_VERSION): (0, "[]", ""),
        }
        for s in slugs:
            n = int(s[1:])
            mine = next(p for p in prs if p["number"] == n)
            answers[("gh", "pr", "list", "--head", f"worktree-{s}")] = (0, json.dumps([
                {"state": "OPEN", "url": f"https://x/pull/{n}", "headRefOid": SHA, "baseRefName": mine["baseRefName"],
                 "isDraft": mine["isDraft"]}]), "")
        for p in prs:
            n = str(p["number"])
            answers[("gh", "pr", "checks", n)] = raw(per(checks, p["number"]))
            m = per(mergeable, p["number"])
            answers[("gh", "pr", "view", n)] = raw({"mergeable": m}) if isinstance(m, str) else (
                [raw({"mergeable": x}) for x in m] if isinstance(m, list) else m)
        answers.update(extra or {})
        finished = [{"id": f"id-{s}", "sessionId": f"sid-{s}", "cwd": f"{WT}/{s}", "kind": "background",
                     "pid": 7, "status": "idle", "state": "done"} for s in slugs]
        return answers, [DISPATCHER | {"name": SESSION}, *finished], slugs

    def tip_moved_in_last_fetch(self):
        """Whether the default branch's tip, as the last `git fetch` left it, holds a merge of this command: a fetch
        made before a merge still shows the old tip, which every head then contains."""
        merges, seen = 0, 0
        for call in self.fake.calls:
            if call[:3] == ["gh", "pr", "merge"]:
                merges += 1
            elif call[:2] == ["git", "fetch"]:
                seen = merges
        return seen > 0

    def merge(self, *argv, prs, **kw):
        answers, sessions, slugs = self.world(prs, **{k: kw.pop(k) for k in list(kw) if k in (
            "checks", "mergeable", "state", "tasks", "local", "extra")})
        return self.cli("merge", *argv, answers=answers, sessions=sessions, entries=slugs)

    def gh_mutations(self):
        return [c[1:] for c in self.fake.calls if c[:3] in (["gh", "pr", "edit"], ["gh", "pr", "ready"],
                                                              ["gh", "pr", "merge"])]

    def pr_calls(self):
        return [c[1:] for c in self.fake.calls if c[:2] == ["gh", "pr"] and c[2] in
                ("checks", "view", "edit", "ready", "merge")]


class MergeCommandTests(World):
    def test_one_pull_request_merges_and_cleans(self):
        code, out, _ = self.merge("1", prs=[pr(1)])
        self.assertEqual(code, 0)
        self.assertEqual(self.pr_calls(), [
            ["pr", "checks", "1", "--json", "name,bucket"], ["pr", "view", "1", "--json", "mergeable"],
            ["pr", "merge", "1", "--merge", "--match-head-commit", SHA]])
        self.assertIn("#1 merged https://x/pull/1\n", out)
        self.assertIn("kept t1:", out)
        self.assertEqual(self.claude_runs(), [])

    def test_a_draft_is_marked_ready_first(self):
        code, _, _ = self.merge("1", prs=[pr(1, draft=True)])
        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in self.pr_calls()][-2:], [["pr", "ready"], ["pr", "merge"]])

    def test_a_stack_named_in_reverse_merges_the_bottom_and_stops_the_next_behind(self):
        code, out, _ = self.merge("2", "1", prs=[pr(1), pr(2, base="worktree-t1")], extra=stacked_base())
        self.assertEqual(code, 1)
        self.assertEqual(self.pr_calls(), [
            ["pr", "checks", "1", "--json", "name,bucket"], ["pr", "view", "1", "--json", "mergeable"],
            ["pr", "merge", "1", "--merge", "--match-head-commit", SHA]])
        self.assertLess(out.index("#1 merged"), out.index(self.behind(2)))

    def test_a_base_merged_earlier_is_retargeted_in_one_pass_and_merged_in_the_next(self):
        merged = (0, json.dumps([{"state": "MERGED", "url": "u", "headRefOid": "z", "baseRefName": "main"}]), "")
        code, out, _ = self.merge("2", prs=[pr(2, base="worktree-t1")],
                                  extra={("gh", "pr", "list", "--head", "worktree-t1"): merged})
        self.assertEqual(code, 1)
        self.assertIn("#2 stopped: its base was changed to main in this pass: it merges on the next one\n", out)
        self.assertEqual([c[:2] for c in self.pr_calls()], [["pr", "edit"], ["pr", "checks"]])
        self.setUp()
        code, out, _ = self.merge("2", prs=[pr(2)])
        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in self.pr_calls()], [["pr", "checks"], ["pr", "view"], ["pr", "merge"]])
        self.assertIn("#2 merged", out)

    def test_a_dry_run_on_a_merged_base_says_so_and_changes_nothing(self):
        merged = (0, json.dumps([{"state": "MERGED", "url": "u", "headRefOid": "z", "baseRefName": "main"}]), "")
        code, out, _ = self.merge("2", "--dry-run", prs=[pr(2, base="worktree-t1")],
                                  extra={("gh", "pr", "list", "--head", "worktree-t1"): merged})
        self.assertEqual(code, 0)
        self.assertEqual(out, "#2 would merge (its base is changed to main first; it merges on the pass after that)\n")
        self.assertEqual(self.gh_mutations(), [])

    def test_a_base_that_is_open_and_not_selected_is_a_stop(self):
        code, out, _ = self.merge("2", prs=[pr(1), pr(2, base="worktree-t1")])
        self.assertEqual(code, 1)
        self.assertIn("#2 stopped: its base worktree-t1 is not main", out)
        self.assertEqual(self.gh_mutations(), [])

    def test_a_base_merged_into_another_branch_is_a_stop(self):
        other = (0, json.dumps([{"state": "MERGED", "url": "u", "headRefOid": "z", "baseRefName": "dev"}]), "")
        code, out, _ = self.merge("2", prs=[pr(2, base="worktree-t1")],
                                  extra={("gh", "pr", "list", "--head", "worktree-t1"): other})
        self.assertEqual(code, 1)
        self.assertIn("#2 stopped: its base", out)

    def test_each_blocker(self):
        checks = lambda *buckets: [{"name": f"c{i}", "bucket": b} for i, b in enumerate(buckets)]
        cases = {
            "fork": (dict(prs=[pr(1, fork=True)]), "another repository"),
            "no task row": (dict(prs=[pr(1)], tasks=[]), "no task worktree has its head branch"),
            "motion": (dict(prs=[pr(1)], state="working"), "phase motion (declared working)"),
            "blocked": (dict(prs=[pr(1)], state="blocked"), "phase blocked (declared blocked)"),
            "local head differs": (dict(prs=[pr(1)], local="other"), "worktree head is not the pull request's head"),
            "no checks": (dict(prs=[pr(1)], checks=[]), "no check passed"),
            "gh checks printed nothing, a check required": (dict(prs=[pr(1)], checks=NO_CHECKS, extra=RULES_REQUIRE), CHECKS_TO_COME),
            "gh checks printed nothing, none required": (dict(prs=[pr(1)], checks=NO_CHECKS, extra=RULES_NONE), NO_CI),
            "gh checks printed nothing, rules unreadable": (dict(prs=[pr(1)], checks=NO_CHECKS, extra={BRANCH_RULE: (1, "", "HTTP 403")}),
                                                            "gh pr checks failed: no checks reported; "
                                                            "the merge rules of main could not be read: HTTP 403"),
            "failed": (dict(prs=[pr(1)], checks=checks("pass", "fail")), "failed or cancelled checks: c1"),
            "cancelled": (dict(prs=[pr(1)], checks=checks("pass", "cancel")), "failed or cancelled checks: c1"),
            "only skipped": (dict(prs=[pr(1)], checks=checks("skipping", "skipping")), "no check passed"),
            "pending": (dict(prs=[pr(1)], checks=checks("pass", "pending")), "checks are still running"),
            "pending, none passed": (dict(prs=[pr(1)], checks=checks("pending")), "checks are still running"),
            "pending and failed": (dict(prs=[pr(1)], checks=checks("fail", "pending")), "failed or cancelled"),
            "base unreadable": (dict(prs=[pr(2, base="worktree-t1")],
                                     extra={("gh", "pr", "list", "--head", "worktree-t1"): (1, "", "boom")}),
                                "cannot read the pull request of its base worktree-t1"),
            "conflicting": (dict(prs=[pr(1)], mergeable="CONFLICTING"), "conflicts with its base"),
            "never computed": (dict(prs=[pr(1)], mergeable="UNKNOWN"), "not computed"),
            "view fails": (dict(prs=[pr(1)], mergeable=(1, "", "boom")), "boom"),
            "retarget fails": (dict(prs=[pr(2, base="worktree-t1")],
                                    extra={("gh", "pr", "list", "--head", "worktree-t1"): (0, json.dumps([
                                        {"state": "MERGED", "url": "u", "headRefOid": "z", "baseRefName": "main"}]), ""),
                                           ("gh", "pr", "edit"): (1, "", "no edit")}), "gh pr edit 2 --base main: no edit"),
            "ready fails": (dict(prs=[pr(1, draft=True)], extra={("gh", "pr", "ready"): (1, "", "no ready")}),
                            "gh pr ready 1: no ready"),
            "merge fails": (dict(prs=[pr(1)], extra={("gh", "pr", "merge"): (1, "", "head moved")}),
                            f"gh pr merge 1 --merge --match-head-commit {SHA}: head moved"),
        }
        for label, (kw, why) in cases.items():
            with self.subTest(label), mock.patch.object(factory, "time", FakeTime(sleep=mock.Mock())):
                self.setUp()
                number = kw["prs"][0]["number"]
                code, out, _ = self.merge(str(number), **kw)
                self.assertEqual(code, 1)
                self.assertIn(f"#{number} stopped: ", out)
                self.assertIn(why, out)
                self.assertNotIn("merged https", out)
                self.assertNotIn("kept", out)
                if label not in ("retarget fails", "ready fails", "merge fails"):
                    self.assertEqual(self.gh_mutations(), [])

    def test_unknown_five_times_waits_between_asks(self):
        sleep = mock.Mock()
        with mock.patch.object(factory, "time", FakeTime(sleep=sleep)):
            code, out, _ = self.merge("1", prs=[pr(1)], mergeable="UNKNOWN")
        self.assertEqual(code, 1)
        self.assertEqual(sum(c[:3] == ["gh", "pr", "view"] for c in self.fake.calls), 5)
        self.assertEqual(sleep.call_args_list, [mock.call(3)] * 4)
        self.assertIn("#1 stopped: GitHub has not computed", out)

    def test_unknown_then_mergeable_merges(self):
        sleep = mock.Mock()
        with mock.patch.object(factory, "time", FakeTime(sleep=sleep)):
            code, out, _ = self.merge("1", prs=[pr(1)], mergeable=["UNKNOWN", "MERGEABLE"])
        self.assertEqual(code, 0)
        self.assertEqual(sleep.call_count, 1)
        self.assertIn("#1 merged", out)

    def behind(self, n):
        return f"#{n} stopped: its base has moved since its head: bring it up to date (the lander does when its turn comes) so its checks run on the combination"

    def test_a_stop_ends_the_run(self):
        code, out, _ = self.merge("1", "2", "3", prs=[pr(1), pr(2), pr(3)])
        self.assertEqual(code, 1)
        self.assertIn("#1 merged", out)
        self.assertIn(self.behind(2) + "\n#3 not attempted\n", out)
        self.assertEqual([c[1] for c in self.gh_mutations()], ["merge"])
        self.assertEqual(self.gh_mutations()[0][2], "1")
        self.assertIn("kept t1:", out)

    def test_siblings_on_one_base_merge_the_first_and_stop_behind(self):
        code, out, _ = self.merge("1", "2", "3", prs=[pr(1), pr(2, base="worktree-t1"), pr(3, base="worktree-t1")],
                                  extra=stacked_base())
        self.assertEqual(code, 1)
        self.assertIn("#1 merged", out)
        self.assertIn(self.behind(2) + "\n#3 not attempted\n", out)

    def test_a_base_merged_in_an_earlier_command_and_main_moved_since_is_behind(self):
        merged = (0, json.dumps([{"state": "MERGED", "url": "u", "headRefOid": "z", "baseRefName": "main"}]), "")
        code, out, _ = self.merge("5", prs=[pr(5, base="worktree-t9")],
                                  extra={("gh", "pr", "list", "--head", "worktree-t9"): merged,
                                         ("git", "merge-base", "--is-ancestor"): (1, "", "")})
        self.assertEqual(code, 1)
        self.assertIn(self.behind(5), out)
        self.assertEqual(self.gh_mutations(), [["pr", "edit", "5", "--base", "main"]])

    def test_every_pull_request_gets_a_fresh_fetch(self):
        self.merge("1", "2", prs=[pr(1), pr(2)])
        self.assertEqual(sum(c[:2] == ["git", "fetch"] for c in self.fake.calls), 2)

    def test_nothing_merged_runs_no_clean(self):
        code, out, _ = self.merge("1", "2", prs=[pr(1), pr(2)], checks=[])
        self.assertEqual(code, 1)
        self.assertIn("#2 not attempted", out)
        self.assertNotIn("kept", out)

    def test_finished_probes_in_the_worktree_do_not_skip_a_task_for_its_phase(self):
        answers, sessions, slugs = self.world([pr(1)])
        probes = [{"id": f"p{i}", "name": f"probe{i}-t1", "kind": "background", "state": state, "cwd": f"{WT}/t1"}
                  for i, state in enumerate(("done", "stopped"))]
        code, out, _ = self.cli("merge", "1", answers=answers, sessions=[*sessions, *probes], entries=slugs)
        self.assertEqual(code, 0)
        self.assertNotIn("skipped", out)
        self.assertIn("#1 merged", out)

    def test_an_exited_session_in_the_worktree_does_not_hold_a_handed_over_task(self):
        answers, sessions, slugs = self.world([pr(1)])
        exited = {"id": "gone", "name": "scratch-t1", "kind": "background", "state": "failed", "cwd": f"{WT}/t1"}
        code, out, _ = self.cli("merge", "1", answers=answers, sessions=[*sessions, exited], entries=slugs)
        self.assertEqual(code, 0)
        self.assertNotIn("skipped", out)
        self.assertIn("#1 merged", out)

    def test_a_session_with_a_process_in_the_worktree_holds_a_handed_over_task_and_is_named(self):
        answers, sessions, slugs = self.world([pr(1)])
        live = {"id": "live", "name": "scratch-t1", "kind": "background", "state": "working", "status": "busy", "pid": 9,
                "cwd": f"{WT}/t1"}
        code, out, _ = self.cli("merge", "1", answers=answers, sessions=[*sessions, live], entries=slugs)
        self.assertNotIn("#1 merged", out)
        self.assertIn("task t1 is in phase motion (declared handed-over): background session live is not finished "
                      "(status busy, state working)", out)

    def test_an_interactive_session_in_the_worktree_holds_a_handed_over_task(self):
        answers, sessions, slugs = self.world([pr(1)])
        mine = {"id": "me", "name": "scratch-t1", "kind": "interactive", "cwd": f"{WT}/t1"}
        code, out, _ = self.cli("merge", "1", answers=answers, sessions=[*sessions, mine], entries=slugs)
        self.assertNotIn("#1 merged", out)
        self.assertIn("(declared handed-over): an interactive session is open in it", out)

    def test_all_skips_tasks_not_handed_over(self):
        code, out, _ = self.merge("--all", prs=[pr(1), pr(2), pr(3, base="worktree-t2")],
                                  state={"t1": "handed-over", "t2": "working", "t3": "handed-over"},
                                  tasks=["t1", "t2", "t3"])
        self.assertEqual(code, 0)
        self.assertIn("#2 skipped: task t2 is in phase motion (declared working)\n", out)
        self.assertIn("#3 skipped: its base worktree-t2 was skipped\n", out)
        self.assertEqual([c[1] for c in self.gh_mutations()], ["merge"])
        self.assertNotIn("stopped", out)

    def test_two_pull_requests_on_the_default_branch_merge_one_and_stop_the_other(self):
        code, out, _ = self.merge("1", "2", prs=[pr(1), pr(2)])
        self.assertEqual(code, 1)
        self.assertIn("#1 merged", out)
        self.assertIn(self.behind(2), out)
        self.assertEqual([c[2] for c in self.gh_mutations() if c[1] == "merge"], ["1"])
        self.assertFalse(any(c[:4] == ["gh", "pr", "checks", "2"] for c in self.fake.calls))

    def test_a_named_number_that_is_not_open_exits_2(self):
        code, _, err = self.merge("9", prs=[pr(1)])
        self.assertEqual(code, 2)
        self.assertIn("#9 is not an open pull request", err)
        self.assertEqual(self.gh_mutations(), [])

    def test_usage(self):
        for argv in ((), ("1", "--all")):
            with self.subTest(argv):
                self.assertEqual(self.merge(*argv, prs=[pr(1)])[0], 2)
                self.assertEqual(self.gh_mutations(), [])

    def test_sessions_unlistable_exits_1_with_nothing_done(self):
        code, _, err = self.merge("1", prs=[pr(1)], extra={("claude", "agents"): (1, "", "boom")})
        self.assertEqual(code, 1)
        self.assertIn("nothing done", err)
        self.assertEqual(self.pr_calls(), [])

    def test_gh_pr_list_failing_exits_1_with_nothing_done(self):
        code, _, err = self.merge("1", prs=[pr(1)], extra={("gh", "pr", "list", "--state", "open"): (1, "", "boom")})
        self.assertEqual(code, 1)
        self.assertIn("boom", err)
        self.assertEqual(self.pr_calls(), [])


class DryRunTests(World):
    def test_dry_run_changes_nothing_and_every_pull_request_after_the_first_would_be_behind(self):
        prs = [pr(1, draft=True), pr(2, base="worktree-t1"), pr(3), pr(4)]
        code, out, _ = self.merge("--dry-run", "--all", prs=prs)
        self.assertEqual(code, 1)
        why = "its base has moved since its head: bring it up to date (the lander does when its turn comes) so its checks run on the combination"
        self.assertEqual(out.splitlines(), [
            "#1 would merge (draft: would be marked ready)",
            "#2 would stop: " + why.format(2), "#3 would stop: " + why.format(3), "#4 would stop: " + why.format(4)])
        self.assertEqual(self.gh_mutations(), [])
        self.assertFalse(self.fake.ran("claude", "rm"))

    def test_dry_run_exits_0_when_all_would_merge(self):
        code, out, _ = self.merge("1", "--dry-run", prs=[pr(1)])
        self.assertEqual((code, out), (0, "#1 would merge\n"))


def approval_gh(pages, permissions, asked=None):
    """A `p["gh"]`: `pages` {reviews|comments|events: the pages of that list}, permissions {login: permission}."""
    def gh(kind, *args):
        if asked is not None:
            asked.append(args)
        if "--slurp" in args:
            return pages[args[-1].rsplit("/", 1)[1]]
        return {"permission": permissions[args[1].split("/")[4]]}
    return gh


PERMISSIONS = {"andrei": "admin", "dev": "write", "other": "write", "octocat": "read"}
DRAFT = "approved only while it was a draft"


class ApprovalTests(unittest.TestCase):
    def approval(self, *comments, reviews=(), events=(), draft=False, asked=None, pages=None, permissions=None):
        pages = pages or {"comments": [list(comments)], "reviews": [list(reviews)], "events": [list(events)]}
        p = {"gh": approval_gh(pages, permissions or PERMISSIONS, asked), "lgtm_from_author": True}
        return factory.approval(p, pr(1, draft=draft), {})

    def test_body_variants(self):
        cases = {"lgtm": True, " LGTM\n": True, "Lgtm": True, "lgtm!": False, "lgtm, thanks": False,
                 "not lgtm": False, "": False}
        for body, approved in cases.items():
            with self.subTest(body=body):
                self.assertEqual(self.approval(comment(body))[0] is None, approved)

    def test_a_commenter_without_write_access_is_ignored(self):
        self.assertEqual(self.approval(comment(login="octocat"))[0][0], "unapproved")
        self.assertEqual(self.approval(comment(login="octocat"), permissions={"octocat": "none"})[0][0], "unapproved")
        self.assertIsNone(self.approval(comment(login="dev"))[0])

    def test_the_newest_approval_wins_over_pages_and_order(self):
        pages = {"comments": [[comment(at=NOW - 10)], [comment(at=NOW - 500), comment("hello", at=NOW)]],
                 "reviews": [[]], "events": [[]]}
        self.assertEqual(self.approval(pages=pages), (None, iso(NOW - 10)))

    def test_the_time_is_that_of_the_newest_standing_approval_of_any_login(self):
        self.assertEqual(self.approval(comment(login="dev", at=NOW - 30), reviews=[review(login="other", at=NOW - 90)])[1], iso(NOW - 30))

    def test_permission_is_asked_once_per_login(self):
        asked = []
        self.approval(comment(at=NOW - 3), comment(at=NOW - 2), comment(at=NOW - 1), asked=asked)
        self.assertEqual(sum("collaborators" in a[1] for a in asked), 1)
        self.assertIn(("api", "repos/{owner}/{repo}/collaborators/andrei/permission"), asked)

    def test_permission_is_not_asked_for_other_comments(self):
        asked = []
        self.approval(comment("looks good"), asked=asked)
        self.assertEqual(sum("collaborators" in a[1] for a in asked), 0)

    def test_an_unexpected_shape_is_a_pending_stop(self):
        p = {"gh": lambda kind, *args: [{"body": "lgtm"}], "lgtm_from_author": True}
        stop, at = factory.approval(p, pr(1), {})
        self.assertEqual((stop[0], at), ("pending", None))

    def test_an_lgtm_then_a_request_for_changes_by_the_same_login_is_unapproved_and_a_newer_lgtm_approves_again(self):
        given = comment(login="dev", at=NOW - 300)
        withdrawn = review("CHANGES_REQUESTED", login="dev", at=NOW - 200)
        stop, _ = self.approval(given, reviews=[withdrawn])
        self.assertEqual(stop[0], "unapproved")
        self.assertNotIn(DRAFT, stop[1])
        self.assertEqual(self.approval(given, comment(login="dev", at=NOW - 100), reviews=[withdrawn]), (None, iso(NOW - 100)))

    def test_a_request_for_changes_of_another_login_does_not_withdraw(self):
        approved = comment(login="dev", at=NOW - 300)
        self.assertEqual(self.approval(approved, reviews=[review("CHANGES_REQUESTED", login="other", at=NOW - 200)])[0], None)

    def test_a_dismissal_withdraws_an_approving_review(self):
        self.assertEqual(self.approval(reviews=[review(at=NOW - 300), review("DISMISSED", at=NOW - 200)])[0][0], "unapproved")

    def test_an_approving_review_or_lgtm_given_while_a_draft_is_an_unapproved_stop_that_says_so(self):
        drafted = [event("convert_to_draft", NOW - 600)]
        for label, kw in {"review": dict(reviews=[review(at=NOW - 300)]), "lgtm": dict(comments=[comment(at=NOW - 300)])}.items():
            with self.subTest(label):
                stop, at = self.approval(*kw.get("comments", ()), reviews=kw.get("reviews", ()), events=drafted)
                self.assertEqual((stop[0], at), ("unapproved", None))
                self.assertIn(DRAFT, stop[1])

    def test_an_approval_given_while_ready_survives_a_later_draft_and_ready_again(self):
        events = [event("convert_to_draft", NOW - 200), event("ready_for_review", NOW - 100)]
        self.assertEqual(self.approval(reviews=[review(at=NOW - 300)], events=events), (None, iso(NOW - 300)))
        self.assertEqual(self.approval(comment(at=NOW - 300), events=events), (None, iso(NOW - 300)))

    def test_a_draft_time_approval_of_a_login_does_not_replace_its_ready_time_one(self):
        events = [event("convert_to_draft", NOW - 200)]
        got = self.approval(reviews=[review(at=NOW - 300), review(at=NOW - 100)], events=events)
        self.assertEqual(got, (None, iso(NOW - 300)))

    def test_a_draft_time_approval_does_not_withdraw_nor_hide_a_request_for_changes(self):
        events = [event("convert_to_draft", NOW - 400)]
        stop, _ = self.approval(reviews=[review("CHANGES_REQUESTED", at=NOW - 300), review(at=NOW - 100)], events=events)
        self.assertEqual(stop[0], "unapproved")

    def test_the_draft_state_at_a_time(self):
        at = iso(NOW - 100)
        ready, to_draft = event("ready_for_review", NOW - 500), event("convert_to_draft", NOW - 500)
        later = event("convert_to_draft", NOW - 50)
        cases = {"no event, flag draft": ([], True, True), "no event, flag ready": ([], False, False),
                 "the first event is ready_for_review: it started as a draft": ([event("ready_for_review", NOW - 50)], False, True),
                 "the first event is convert_to_draft: it started ready": ([later], True, False),
                 "the newest event at or before the time decides: ready": ([to_draft, event("ready_for_review", NOW - 100)], True, False),
                 "the newest event at or before the time decides: draft": ([ready, event("convert_to_draft", NOW - 100)], False, True),
                 "an event after the time is not read": ([ready, later], True, False)}
        for label, (events, flag, draft) in cases.items():
            with self.subTest(label):
                self.assertEqual(factory.was_draft(events, pr(1, draft=flag), at), draft)

    def test_events_that_cannot_be_read_are_a_pending_stop_and_are_read_only_for_an_approval(self):
        def gh(kind, *args):
            if args[-1].endswith("/events"):
                raise factory.NotEvaluated("boom")
            return approval_gh({"comments": [[comment()]], "reviews": [[]]}, PERMISSIONS)(kind, *args)
        stop, at = factory.approval({"gh": gh, "lgtm_from_author": True}, pr(1), {})
        self.assertEqual((stop[0], at), ("pending", None))
        self.assertIn("boom", stop[1])
        stop, _ = factory.approval({"gh": lambda kind, *args: [[]] if "--slurp" in args else {}, "lgtm_from_author": True}, pr(1), {})
        self.assertEqual(stop[0], "unapproved")


class ApprovedTests(World):
    """`factory merge --approved`: GitHub's own records must hold a valid approval, read at that moment."""

    def approved(self, prs, comments=None, *argv, events=None, reviews=None, **kw):
        answers, sessions, slugs = self.world(prs, **kw)
        for p in prs:
            n = p["number"]
            answers[("gh", "api", "--paginate", "--slurp", REVIEWS % n)] = raw([(reviews or {}).get(n, [])])
            answers[("gh", "api", "--paginate", "--slurp", COMMENTS % n)] = raw([(comments or {}).get(n, [])])
            answers[("gh", "api", "--paginate", "--slurp", EVENTS % n)] = raw([(events or {}).get(n, [])])
        for login, permission in {"andrei": "admin", "dev": "write", "reader": "read"}.items():
            answers[("gh", "api", f"repos/{{owner}}/{{repo}}/collaborators/{login}/permission")] = raw(
                {"permission": permission})
        answers.update(kw.get("extra") or {})
        return self.cli("merge", "--approved", *(argv or [str(p["number"]) for p in prs]), answers=answers,
                        sessions=sessions, entries=slugs)

    def merges(self):
        return [c[2] for c in self.gh_mutations() if c[1] == "merge"]

    def refused(self, review_decision, state="BLOCKED", **kw):
        view = {k: v for k, v in {"reviewDecision": review_decision, "mergeStateStatus": state}.items() if v is not None}
        return self.approved([pr(1)], {1: [comment()]}, extra={
            ("gh", "pr", "merge"): (1, "", "base branch policy prohibits the merge"),
            ("gh", "pr", "view", "1", "--json", "reviewDecision,mergeStateStatus"): raw(view), **kw.pop("extra", {})}, **kw)

    def test_a_merge_github_refuses_for_a_review_says_so_before_the_raw_text(self):
        raw_text = "gh pr merge 1 --merge --match-head-commit sha-1: base branch policy prohibits the merge"
        for decision, what in (("REVIEW_REQUIRED", "a review is still required"),
                               ("CHANGES_REQUESTED", "a reviewer requested changes")):
            with self.subTest(decision):
                self.setUp()
                code, out, _ = self.refused(decision)
                self.assertEqual(code, 1)
                self.assertIn(f"#1 stopped: {factory.REFUSED}{what} (reviewDecision {decision}, mergeStateStatus BLOCKED); {raw_text}\n", out)

    def test_the_merge_state_is_left_out_when_empty_or_absent(self):
        for label, state in (("empty", ""), ("absent", None)):
            with self.subTest(label):
                self.setUp()
                _, out, _ = self.refused("REVIEW_REQUIRED", state)
                self.assertIn(f"{factory.REFUSED}a review is still required (reviewDecision REVIEW_REQUIRED); gh pr merge 1", out)

    def test_a_refusal_no_record_explains_is_kind_refused_and_says_what_was_read(self):
        view = ("gh", "pr", "view", "1", "--json", "reviewDecision,mergeStateStatus")
        for label, decision, seen, extra in (
                ("empty", "", "reviewDecision none, mergeStateStatus BLOCKED, checks passed", {}),
                ("absent", None, "reviewDecision none, mergeStateStatus BLOCKED, checks passed", {}),
                ("approved", "APPROVED", "reviewDecision APPROVED, mergeStateStatus BLOCKED, checks passed", {}),
                ("view unreadable", "", "reviewDecision unreadable, mergeStateStatus unreadable, checks passed", {view: (1, "", "boom")}),
                ("checks unreadable", "APPROVED", "reviewDecision APPROVED, mergeStateStatus BLOCKED, checks unreadable",
                 {("gh", "pr", "checks", "1"): [raw(GREEN), (1, "", "boom")]})):
            with self.subTest(label):
                self.setUp()
                code, out, _ = self.refused(decision, extra=extra)
                self.assertEqual(code, 1)
                self.assertIn(f"#1 stopped: GitHub refused the merge and nothing it shows explains why ({seen}); "
                              "gh pr merge 1 --merge --match-head-commit sha-1: base branch policy prohibits the merge\n", out)
                self.assertNotIn(factory.REFUSED, out)

    def test_a_refusal_while_a_check_runs_again_is_kind_pending_with_its_start(self):
        again = [{"name": "test", "bucket": "pass"}, {"name": "lint", "bucket": "pending", "startedAt": "2026-01-02T03:04:05Z"}]
        code, out, _ = self.approved([pr(1)], {1: [comment(n=1)]}, extra={
            ("gh", "pr", "merge"): (1, "", "base branch policy prohibits the merge"),
            ("gh", "pr", "checks", "1"): [raw(GREEN), raw(again)],
            ("gh", "pr", "view", "1", "--json", "reviewDecision,mergeStateStatus"): raw(
                {"reviewDecision": "APPROVED", "mergeStateStatus": "CLEAN"})})
        self.assertEqual(code, 1)
        self.assertIn("#1 stopped: GitHub refused the merge while a check ran again on this head: "
                      "lint (started 2026-01-02T03:04:05Z); gh pr merge 1 --merge", out)

    def test_a_human_authors_own_lgtm_is_refused_for_a_review_and_nothing_is_read_before_a_merge_that_succeeds(self):
        code, out, _ = self.refused("REVIEW_REQUIRED")
        self.assertEqual(code, 1)
        self.assertIn(f"{factory.REFUSED}a review is still required (reviewDecision REVIEW_REQUIRED, mergeStateStatus BLOCKED); gh pr merge 1 --merge --match-head-commit", out)
        self.setUp()
        code, out, _ = self.approved([pr(1)], {1: [comment()]})
        self.assertEqual((code, self.merges()), (0, ["1"]))
        self.assertIn("#1 merged", out)
        self.assertFalse(any("reviewDecision" in part for c in self.pr_calls() for part in c))

    def test_a_review_on_the_head_merges(self):
        code, out, _ = self.approved([pr(1)], reviews={1: [review()]})
        self.assertEqual(code, 0)
        self.assertIn("#1 merged https://x/pull/1\n", out)
        self.assertEqual(self.merges(), ["1"])
        self.assertEqual(self.claude_runs(), [])

    def test_an_lgtm_newer_than_the_push_merges(self):
        code, out, _ = self.approved([pr(1)], {1: [comment()]})
        self.assertEqual((code, self.merges()), (0, ["1"]))
        self.assertIn("#1 merged", out)

    def test_nothing_that_approves_is_a_stop_with_nothing_changed(self):
        cases = {"no review, no lgtm": ({}, {}),
                 "an lgtm that is not exactly lgtm": ({1: [comment("lgtm, thanks")]}, {}),
                 "a review that only comments": ({}, {1: [review("COMMENTED")]}),
                 "the author's own review": ({}, {1: [review(login="andrei")]}),
                 "a login without write access": ({}, {1: [review(login="reader")]}),
                 "a bot": ({}, {1: [review(login="factory[bot]", type="Bot")]}),
                 "an lgtm from a login without write access": ({1: [comment(login="reader")]}, {})}
        for label, (comments, reviews) in cases.items():
            with self.subTest(label):
                self.setUp()
                code, out, _ = self.approved([pr(1)], comments, reviews=reviews)
                self.assertEqual(code, 1)
                self.assertIn("#1 stopped: not approved on GitHub", out)
                self.assertEqual(self.gh_mutations(), [])
                self.assertFalse(any("factory[bot]" in part for c in self.fake.calls for part in c))

    def test_an_approval_stands_across_a_new_commit_whatever_the_head_it_was_given_on(self):
        old = {1: [comment(at=NOW - 7200)]}
        for label, kw in {"a review on an older commit": dict(reviews={1: [review(sha="old")]}),
                          "an lgtm older than the push": dict(comments=old)}.items():
            with self.subTest(label):
                self.setUp()
                code, out, _ = self.approved([pr(1)], kw.get("comments"), reviews=kw.get("reviews"))
                self.assertEqual((code, self.merges()), (0, ["1"]))

    def test_an_approval_given_only_while_a_draft_is_not_one_and_the_line_says_so(self):
        for label, kw in {"review": dict(reviews={1: [review()]}), "lgtm": dict(comments={1: [comment()]})}.items():
            with self.subTest(label):
                self.setUp()
                code, out, _ = self.approved([pr(1, draft=True)], kw.get("comments"), reviews=kw.get("reviews"))
                self.assertEqual(code, 1)
                self.assertIn(f"#1 stopped: not approved on GitHub: it was {DRAFT}", out)
                self.assertEqual(self.gh_mutations(), [])

    def test_a_later_verdict_withdraws_an_approval_and_a_comment_does_not(self):
        cases = {"changes requested": ([review(at=NOW - 120), review("CHANGES_REQUESTED")], False),
                 "dismissed": ([review(at=NOW - 120), review("DISMISSED")], False),
                 "listed out of order": ([review("CHANGES_REQUESTED"), review(at=NOW - 120)], False),
                 "commented": ([review(at=NOW - 120), review("COMMENTED")], True)}
        for label, (reviews, merged) in cases.items():
            with self.subTest(label):
                self.setUp()
                self.approved([pr(1)], reviews={1: reviews})
                self.assertEqual(self.merges(), ["1"] if merged else [])

    def test_a_bots_lgtm_and_verdicts_neither_approve_nor_withdraw_an_approval(self):
        comments = [comment(login="rev-bot", type="Bot", at=NOW - 30)]
        reviews = [review("APPROVED", login="rev-bot", type="Bot", at=NOW - 30), review("CHANGES_REQUESTED", login="rev-bot", type="Bot", at=NOW - 20)]
        for label, lgtm in (("approved", [comment()]), ("unapproved", [])):
            with self.subTest(label):
                self.setUp()
                without = self.approved([pr(1)], {1: lgtm})
                merged = self.merges()
                self.setUp()
                with_bots = self.approved([pr(1)], {1: lgtm + comments}, reviews={1: reviews})
                self.assertEqual((with_bots, self.merges()), (without, merged))
                self.assertEqual(merged, ["1"] if lgtm else [])

    def test_lgtm_from_author_false_leaves_the_author_out_only(self):
        (self.store / "settings.toml").write_text('[merging]\nlgtm_from_author = false\n')
        self.approved([pr(1)], {1: [comment()]})
        self.assertEqual(self.gh_mutations(), [])
        self.approved([pr(1)], {1: [comment(login="dev")]})
        self.assertEqual(self.merges(), ["1"])

    def test_a_fork_is_a_stop_before_any_approval_is_read(self):
        code, out, _ = self.approved([pr(1, fork=True)], {1: [comment()]})
        self.assertIn("#1 stopped: its head is in another repository", out)
        self.assertFalse(any(COMMENTS % 1 in c or REVIEWS % 1 in c for c in self.fake.calls))

    def test_the_permission_of_a_login_is_asked_once_across_pull_requests(self):
        self.approved([pr(1), pr(2)], {1: [comment()], 2: [comment(n=2)]})
        self.assertEqual(sum(c[:3] == ["gh", "api", "repos/{owner}/{repo}/collaborators/andrei/permission"]
                             for c in self.fake.calls), 1)
        self.assertEqual(self.merges(), ["1"])

    def test_every_other_check_still_applies(self):
        code, out, _ = self.approved([pr(1)], {1: [comment()]}, checks=[{"name": "t", "bucket": "fail"}])
        self.assertEqual(code, 1)
        self.assertIn("#1 stopped: failed or cancelled checks: t", out)
        self.assertEqual(self.gh_mutations(), [])

    def test_a_failing_reviews_call_is_a_stop_that_changes_nothing(self):
        code, out, _ = self.approved([pr(1)], {1: [comment()]},
                                     extra={("gh", "api", "--paginate", "--slurp", REVIEWS % 1): (1, "", "boom")})
        self.assertEqual(code, 1)
        self.assertIn("#1 stopped: could not read its approval on GitHub: gh api --paginate failed: boom", out)
        self.assertEqual(self.gh_mutations(), [])

    def test_a_reviews_read_that_exits_1_printing_an_empty_list_is_not_a_verdict(self):
        for printed in ("[]", "[[]]"):
            with self.subTest(printed):
                self.setUp()
                code, out, _ = self.approved([pr(1)], {1: [comment()]},
                                             extra={("gh", "api", "--paginate", "--slurp", REVIEWS % 1): (1, printed, "unexpected end of JSON input")})
                self.assertEqual(code, 1)
                self.assertIn("#1 stopped: could not read its approval on GitHub: gh api --paginate failed: unexpected end of JSON input", out)
                self.assertNotIn("not approved", out)
                self.assertEqual(self.gh_mutations(), [])

    def test_a_stack_merges_the_bottom_and_stops_the_next_behind(self):
        code, out, _ = self.approved([pr(2, base="worktree-t1"), pr(1)], {1: [comment()], 2: [comment(n=2)]},
                                     extra=stacked_base())
        self.assertEqual(code, 1)
        self.assertEqual(self.merges(), ["1"])
        self.assertIn("#2 stopped: its base has moved", out)

    def queued(self):
        """The `queue` records, without their `ts`."""
        return [{k: v for k, v in r.items() if k != "ts"} for r in self.records("queue")]

    def merged_record(self, approved_at):
        return {"repo": ROOT, "slug": "t1", "pr": 1, "head": SHA, "step": "merged", "approved_at": approved_at}

    def test_a_merge_records_the_time_of_the_approving_review(self):
        self.approved([pr(1)], reviews={1: [review(at=NOW - 60)]})
        self.assertEqual(self.queued(), [self.merged_record(iso(NOW - 60))])

    def test_a_merge_records_the_time_of_the_lgtm_comment(self):
        self.approved([pr(1)], {1: [comment(at=NOW - 90)]})
        self.assertEqual(self.queued(), [self.merged_record(iso(NOW - 90))])

    def test_a_merge_with_no_approval_required_records_a_null_time(self):
        self.merge("1", prs=[pr(1)])
        self.assertEqual(self.queued(), [self.merged_record(None)])

    def test_a_dry_run_and_a_refused_merge_record_nothing(self):
        self.merge("1", "--dry-run", prs=[pr(1)])
        self.approved([pr(1)])
        self.approved([pr(1)], reviews={1: [review()]}, extra={("gh", "pr", "merge"): (1, "", "head moved")})
        self.assertEqual(self.queued(), [])

    def test_all_skips_what_is_not_approved_and_merges_the_rest(self):
        code, out, _ = self.approved([pr(1), pr(2), pr(3)], {1: [comment()], 3: [comment(n=3)]}, "--all")
        self.assertEqual(code, 1)
        self.assertIn("#2 skipped: not approved on GitHub", out)
        self.assertIn("#3 stopped: its base has moved since its head: bring it up to date (the lander does when its turn comes) so its checks run on the combination", out)
        self.assertEqual(self.merges(), ["1"])

    def test_an_approved_draft_that_is_handed_over_up_to_date_and_green_is_marked_ready_and_merged(self):
        code, out, _ = self.approved([pr(1, draft=True)], {1: [comment()]}, events={1: [event("convert_to_draft", NOW - 30)]})
        self.assertEqual(code, 0)
        self.assertIn("#1 merged", out)
        self.assertEqual([c[:2] for c in self.gh_mutations()], [["pr", "ready"], ["pr", "merge"]])

    def test_a_pull_request_that_only_shares_the_branch_of_the_recorded_one_is_refused_and_the_recorded_one_merges(self):
        both = [pr(1), namesake(draft=True)]
        code, out, _ = self.approved(both, {2: [comment(n=2)]}, "2", extra=RECORDED, tasks=["t1"])
        self.assertEqual(code, 1)
        self.assertIn("#2 stopped: task t1 recorded #1 as its pull request, not this one (opened by andrei)\n", out)
        self.assertEqual(self.gh_mutations(), [])
        self.setUp()
        code, out, _ = self.approved(both, {1: [comment()]}, "1", extra=RECORDED, tasks=["t1"])
        self.assertEqual((code, self.merges()), (0, ["1"]))

    def test_the_recorded_pull_request_still_merges_after_a_hand_push(self):
        new = "sha-2"
        code, _, _ = self.approved([pr(1, sha=new), namesake()], {1: [comment()]}, "1", extra=RECORDED, tasks=["t1"],
                                   local=new)
        self.assertEqual((code, self.merges()), (0, ["1"]))
        self.assertEqual(self.gh_mutations()[-1], ["pr", "merge", "1", "--merge", "--match-head-commit", new])

    def test_an_approved_draft_whose_task_is_working_is_refused_for_the_handover(self):
        code, out, _ = self.approved([pr(1, draft=True)], {1: [comment()]}, state="working")
        self.assertEqual(code, 1)
        self.assertIn("#1 stopped: task t1 is in phase motion (declared working)", out)
        self.assertEqual(self.gh_mutations(), [])

    def test_a_named_number_that_is_not_approved_stops_the_run(self):
        code, out, _ = self.approved([pr(1), pr(2)], {2: [comment(n=2)]}, "1", "2")
        self.assertEqual(code, 1)
        self.assertIn("#1 stopped: not approved on GitHub", out)
        self.assertIn("#2 not attempted", out)

    def test_a_head_behind_its_base_is_refused_in_both_modes(self):
        behind = {("git", "merge-base", "--is-ancestor"): (1, "", "")}
        why = ("#1 stopped: its base has moved since its head: bring it up to date (the lander does when its turn comes) so its checks "
               "run on the combination")
        code, out, _ = self.approved([pr(1)], {1: [comment()]}, extra=behind)
        self.assertEqual(code, 1)
        self.assertIn(why, out)
        self.assertEqual(self.gh_mutations(), [])
        code, out, _ = self.merge("1", prs=[pr(1)], extra=behind)
        self.assertEqual(code, 1)
        self.assertIn(why, out)
        self.assertEqual(self.gh_mutations(), [])
        self.assertEqual(self.pr_calls(), [])

    def test_behind_is_a_stop_not_a_skip_with_all_and_the_rest_is_not_attempted(self):
        code, out, _ = self.approved([pr(1), pr(2)], {1: [comment()], 2: [comment(n=2)]}, "--all",
                                     extra={("git", "merge-base", "--is-ancestor"): (1, "", "")})
        self.assertEqual(code, 1)
        self.assertIn("#1 stopped: its base has moved", out)
        self.assertIn("#2 not attempted", out)

    def test_the_default_branch_is_the_one_compared_when_the_base_has_merged(self):
        merged = (0, json.dumps([{"state": "MERGED", "url": "u", "headRefOid": "z", "baseRefName": "main"}]), "")
        self.merge("2", prs=[pr(2, base="worktree-t1")], extra={("gh", "pr", "list", "--head", "worktree-t1"): merged})
        self.assertIn(["git", "merge-base", "--is-ancestor", "origin/main", SHA], self.fake.calls)

    def test_git_that_cannot_answer_is_pending(self):
        for label, extra in {"fetch": {("git", "fetch"): (1, "", "no network")},
                             "merge-base": {("git", "merge-base", "--is-ancestor"): (128, "", "bad object")}}.items():
            with self.subTest(label):
                self.setUp()
                code, out, _ = self.merge("1", prs=[pr(1)], extra=extra)
                self.assertEqual(code, 1)
                self.assertIn("#1 stopped: ", out)
                self.assertEqual(self.gh_mutations(), [])

    def test_every_pull_request_gets_its_own_fetch(self):
        self.approved([pr(1), pr(2)], {1: [comment()], 2: [comment(n=2)]})
        self.assertEqual(sum(c[:2] == ["git", "fetch"] for c in self.fake.calls), 2)

    def test_all_skips_a_pull_request_stacked_on_a_skipped_one(self):
        code, out, _ = self.approved([pr(1), pr(2, base="worktree-t1"), pr(3)], {3: [comment(n=3)]}, "--all",
                                     reviews={2: [review(n=2)]})
        self.assertEqual(code, 0)
        self.assertIn("#1 skipped: not approved on GitHub", out)
        self.assertIn("#2 skipped: its base worktree-t1 was skipped", out)
        self.assertEqual(self.merges(), ["3"])

    def test_a_dry_run_reads_the_approval_too(self):
        code, out, _ = self.approved([pr(1)], {}, "--dry-run", "1")
        self.assertEqual(code, 1)
        self.assertIn("#1 would stop: not approved on GitHub", out)

    def test_plain_merge_reads_no_approval(self):
        self.merge("1", prs=[pr(1)])
        self.assertFalse(any(c[:2] == ["gh", "api"] and factory.STACKS_VERSION not in c for c in self.fake.calls))
        self.assertEqual(self.merges(), ["1"])


class PullMainTests(World):
    def merged(self, branch, pull, **kw):
        extra = {("git", "rev-parse", "--abbrev-ref"): (0, f"{branch}\n", ""), ("git", "pull"): pull}
        return self.merge("1", prs=[pr(1)], extra=extra, **kw)

    def test_the_main_checkout_on_the_default_branch_is_fast_forwarded_after_a_merge(self):
        _, out, _ = self.merged("main", (0, "", ""))
        self.assertIn(["git", "pull", "--ff-only", "origin", "main"], self.fake.calls)
        self.assertNotIn("not updated", out)

    def test_a_failure_prints_one_line_and_does_not_fail_the_merge(self):
        code, out, _ = self.merged("main", (1, "", "not possible to fast-forward"))
        self.assertEqual(code, 0)
        self.assertIn("main checkout not updated: not possible to fast-forward\n", out)

    def test_another_branch_or_a_stop_leaves_the_checkout_alone(self):
        self.merged("other", (0, "", ""))
        self.assertFalse(self.fake.ran("git", "pull"))
        self.setUp()
        self.merged("main", (0, "", ""), checks=[])
        self.assertFalse(self.fake.ran("git", "pull"))


PENDING = [{"name": "test", "bucket": "pending"}]
FAILED = [{"name": "test", "bucket": "fail"}]


class SyncDraftTests(World):
    def tick(self, prs, orphaned=False, at=None, **kw):
        answers, sessions, slugs = self.world(prs, **kw)
        if orphaned:
            sessions = [s for s in sessions if s.get("name") != SESSION]
        return self.cli("watch", answers=answers, sessions=sessions, entries=slugs, at=at)

    def flips(self):
        return [c[1:] for c in self.fake.calls if c[:3] == ["gh", "pr", "ready"]]

    def test_each_transition_and_each_state_that_is_already_right(self):
        cases = {
            "handed over, green, draft": (dict(prs=[pr(1, draft=True)]), [["pr", "ready", "1"]], "#1 ready for review\n"),
            "handed over, pending, draft": (dict(prs=[pr(1, draft=True)], checks=PENDING), [], ""),
            "handed over, failed, ready": (dict(prs=[pr(1)], checks=FAILED), [["pr", "ready", "1", "--undo"]],
                                           "#1 back to draft: failed or cancelled checks: test\n"),
            "handed over, green, ready": (dict(prs=[pr(1)]), [], ""),
            "working, ready": (dict(prs=[pr(1)], state="working"), [["pr", "ready", "1", "--undo"]],
                               "#1 back to draft: task t1 is in phase motion (declared working)\n"),
            "working, draft": (dict(prs=[pr(1, draft=True)], state="working"), [], ""),
            "blocked, ready": (dict(prs=[pr(1)], state="blocked"), [["pr", "ready", "1", "--undo"]],
                               "#1 back to draft: task t1 is in phase blocked (declared blocked)\n"),
            "head moved, ready": (dict(prs=[pr(1)], local="other"), [["pr", "ready", "1", "--undo"]],
                                  "#1 back to draft: task t1's worktree head is not the pull request's head\n"),
            "no task worktree": (dict(prs=[pr(1)], tasks=[], checks=FAILED), [], ""),
            "a fork": (dict(prs=[pr(1, fork=True)], tasks=["t1"], checks=FAILED), [], ""),
            "settled": (dict(prs=[pr(1)], state="acknowledged", checks=FAILED), [], ""),
        }
        for label, (kw, flips, line) in cases.items():
            with self.subTest(label):
                self.setUp()
                code, out, _ = self.tick(**kw)
                self.assertEqual(code, 0)
                self.assertEqual(self.flips(), flips)
                self.assertEqual("".join(l + "\n" for l in out.splitlines() if l.startswith("#1 ")), line)

    def test_no_checks_in_a_repository_with_no_rules_change_no_flag_and_read_no_rules(self):
        for draft in (True, False):
            with self.subTest(draft=draft):
                self.setUp()
                code, out, _ = self.tick(prs=[pr(1, draft=draft)], checks=NO_CHECKS, extra=RULES_NONE)
                self.assertEqual((self.flips(), self.fake.ran("gh", "api", "repos/{owner}/{repo}/branches/main")), ([], False))
                self.assertIn("#1 draft flag not changed: gh pr checks failed: no checks reported", out)

    def test_a_held_pull_request_with_red_checks_stays_ready(self):
        hold = {"stopped": {"1": {"head": SHA, "kind": "not-ours", "text": "t", "ts": iso(NOW)}}}
        for label, (lander, flips) in {"held": (hold, []), "released": ({**hold, "unblocked": {"1": {}}}, [["pr", "ready", "1", "--undo"]]),
                                     "held at another head": ({"stopped": {"1": {**hold["stopped"]["1"], "head": "old"}}},
                                                              [["pr", "ready", "1", "--undo"]]),
                                     "not held": ({}, [["pr", "ready", "1", "--undo"]])}.items():
            with self.subTest(label):
                self.setUp()
                factory.write_lander(SimpleNamespace(root=ROOT), lander)
                code, out, _ = self.tick([pr(1)], checks=FAILED)
                self.assertEqual(code, 0)
                self.assertEqual(self.flips(), flips)
        for label, (draft, flips) in {"working, ready, held": (False, [["pr", "ready", "1", "--undo"]]),
                                      "working, draft, held": (True, [])}.items():
            with self.subTest(label):
                self.setUp()
                factory.write_lander(SimpleNamespace(root=ROOT), hold)
                code, out, _ = self.tick([pr(1, draft=draft)], checks=FAILED, state="working")
                self.assertEqual(code, 0)
                self.assertEqual(self.flips(), flips)

    def test_a_red_pull_request_the_sync_made_a_draft_is_ready_again_once_held(self):
        hold = {"stopped": {"1": {"head": SHA, "kind": "not-ours", "text": "t", "ts": iso(NOW)}}}
        self.tick([pr(1)], checks=FAILED)  # the tick's sync runs before the pass that holds it
        self.assertEqual(self.flips(), [["pr", "ready", "1", "--undo"]])
        self.setUp()
        factory.write_lander(SimpleNamespace(root=ROOT), hold)
        code, out, _ = self.tick([pr(1, draft=True)], checks=FAILED)
        self.assertEqual(code, 0)
        self.assertEqual(self.flips(), [["pr", "ready", "1"]])
        self.assertIn("#1 ready for review\n", out)

    def test_status_agrees_with_what_the_sync_leaves_on_github(self):
        cases = {
            "working": (dict(state="working", prs=[pr(1)]), True, "motion", None),
            "blocked": (dict(state="blocked", prs=[pr(1)]), True, "blocked", None),
            "handed over, draft": (dict(prs=[pr(1, draft=True)], checks=PENDING), True, "review", "waiting on checks: "),
            "handed over, ready": (dict(prs=[pr(1, draft=True)]), False, "review", "waiting on the human: "),
        }
        for label, (kw, draft, phase, line) in cases.items():
            with self.subTest(label):
                self.setUp()
                self.tick(**kw)
                flips = self.flips()
                left = ("--undo" in flips[-1]) if flips else kw["prs"][0]["isDraft"]
                self.assertEqual(left, draft)
                answers, sessions, slugs = self.world([{**kw["prs"][0], "isDraft": left}], state=kw.get("state", "handed-over"))
                _, out, _ = self.cli("status", "--json", answers=answers, sessions=sessions, entries=slugs)
                (row,) = json.loads(out)["rows"]
                self.assertEqual((row["phase"], row["pr_draft"]), (phase, draft))
                _, out, _ = self.cli("status", answers=answers, sessions=sessions, entries=slugs)
                self.assertEqual([l for l in out.splitlines() if l.startswith("waiting on")],
                                 [] if line is None else [f"{line}t1 https://x/pull/1"])

    def test_status_says_waiting_on_github_for_a_head_whose_merge_it_refused(self):
        said = factory.REFUSED + "a review is still required (reviewDecision REVIEW_REQUIRED, mergeStateStatus BLOCKED); gh pr merge 1 ..."
        cases = {"this head": ({"head": SHA, "kind": "merge", "text": said},
                               "waiting on GitHub: t1 https://x/pull/1: a review is still required "
                               "(reviewDecision REVIEW_REQUIRED, mergeStateStatus BLOCKED)"),
                 "another head": ({"head": "old", "kind": "merge", "text": said}, "waiting on the human: t1 https://x/pull/1"),
                 "another kind": ({"head": SHA, "kind": "ci", "text": said}, "waiting on the human: t1 https://x/pull/1"),
                 "raw text": ({"head": SHA, "kind": "merge", "text": "gh pr merge 1: head moved"},
                              "waiting on the human: t1 https://x/pull/1")}
        for label, (record, line) in cases.items():
            with self.subTest(label):
                self.setUp()
                factory.repo_state(ROOT, "lander", "json").write_text(json.dumps({"stopped": {"1": record}}))
                answers, sessions, slugs = self.world([pr(1)])
                _, out, _ = self.cli("status", answers=answers, sessions=sessions, entries=slugs)
                self.assertEqual([l for l in out.splitlines() if l.startswith("waiting on")], [line])

    def test_status_and_the_rows_say_that_a_head_waits_its_turn(self):
        text = "waiting behind #12: conflicts with main in a.txt"
        cases = {"this head": ({"head": SHA, "kind": "in-line", "text": text}, text, f"waiting its turn: t1 https://x/pull/1: {text}"),
                 "another head": ({"head": "old", "kind": "in-line", "text": text}, None, "waiting on the human: t1 https://x/pull/1"),
                 "another kind": ({"head": SHA, "kind": "conflict", "text": text}, None, "waiting on the human: t1 https://x/pull/1")}
        for label, (record, in_line, line) in cases.items():
            with self.subTest(label):
                self.setUp()
                factory.repo_state(ROOT, "lander", "json").write_text(json.dumps({"stopped": {"1": record}}))
                answers, sessions, slugs = self.world([pr(1)])
                _, out, _ = self.cli("status", answers=answers, sessions=sessions, entries=slugs)
                self.assertEqual([l for l in out.splitlines() if l.startswith("waiting")], [line])
                _, out, _ = self.cli("status", "--json", answers=answers, sessions=sessions, entries=slugs)
                self.assertEqual([r["in_line"] for r in json.loads(out)["rows"]], [in_line])

    def test_the_draft_flag_of_a_pull_request_that_is_not_the_recorded_one_is_left_alone(self):
        for label, kw in {"a draft that would be marked ready": dict(prs=[pr(1), namesake(draft=True)]),
                          "a ready one that would go back to draft": dict(prs=[pr(1, draft=True), namesake()], state="working")}.items():
            with self.subTest(label):
                self.setUp()
                self.tick(tasks=["t1"], extra=RECORDED, **kw)
                self.assertEqual(self.flips(), [])

    def test_each_actor_leaves_the_pull_request_of_another_machines_task_alone(self):
        """Head `worktree-other` has no worktree here, though the store holds a handed-over record for `other`."""
        theirs = lambda **kw: dict(pr(1, **kw), headRefName="worktree-other")
        record = [{"repo": ROOT, "slug": "other", "state": "handed-over", "ts": iso(NOW - 3600)}]
        with self.subTest("sync_drafts"):
            self.seed("tasks", record)
            self.tick([theirs(draft=True)], tasks=[])
            self.assertEqual(self.flips(), [])
            self.setUp()
            self.seed("tasks", record)
            self.tick([theirs()], tasks=[], checks=FAILED)
            self.assertEqual(self.flips(), [])
        with self.subTest("the lander loop"):
            self.setUp()
            self.seed("tasks", record)
            approved = {"latestReviews": [{"state": "APPROVED", "submittedAt": iso(NOW - 60)}], "comments": []}
            self.tick([{**theirs(), **approved}, pr(2)], tasks=["t2"])  # t2 is handed over here, so the tick looks
            self.assertEqual([c for c in self.claude_runs() if "--agent" in c], [])
            self.assertEqual(self.gh_mutations(), [])
        with self.subTest("merge --all"):
            self.setUp()
            self.seed("tasks", record)
            code, out, _ = self.merge("--all", prs=[theirs()], tasks=[])
            self.assertEqual(self.gh_mutations(), [])
            self.assertIn("#1 skipped: no task worktree has its head branch", out)

    def test_unlistable_sessions_change_nothing(self):
        code, out, _ = self.tick([pr(1)], extra={("claude", "agents"): (1, "", "no claude")})
        self.assertEqual(code, 0)
        self.assertIn("drafts not synced: sessions cannot be listed", out)
        self.assertEqual(self.flips(), [])

    def test_unreadable_checks_leave_that_pull_request_and_the_others_are_handled(self):
        code, out, _ = self.tick([pr(1), pr(2, draft=True)], checks={1: (1, "", "boom"), 2: GREEN})
        self.assertEqual(code, 0)
        self.assertIn("#1 draft flag not changed: gh pr checks failed: boom\n", out)
        self.assertIn("#2 ready for review\n", out)
        self.assertEqual(self.flips(), [["pr", "ready", "2"]])

    def test_a_task_whose_head_cannot_be_read_leaves_its_pull_request(self):
        code, out, _ = self.tick([pr(1)], extra={("git", "log"): (1, "", "bad")})
        self.assertEqual(code, 0)
        self.assertIn("#1 draft flag not changed: its task's head cannot be read\n", out)
        self.assertEqual(self.flips(), [])

    def test_an_unreadable_list_changes_nothing(self):
        code, out, _ = self.tick([pr(1, draft=True)], extra={("gh", "pr", "list", "--state", "open"): (1, "", "down")})
        self.assertIn("comments: gh pr list failed: down\n", out)
        self.assertEqual(self.flips(), [])

    def test_a_refusal_is_reported_and_does_not_stop_the_tick(self):
        code, out, _ = self.tick([pr(1, draft=True), pr(2, draft=True)],
                                 extra={("gh", "pr", "ready", "1"): (1, "", "refused")})
        self.assertEqual(code, 0)
        self.assertIn("#1 draft flag not changed: gh pr ready 1: refused\n", out)
        self.assertIn("#2 ready for review\n", out)

    def test_a_green_approved_draft_turns_ready_and_is_queued_as_a_draft_too(self):
        approved = {"latestReviews": [{"state": "APPROVED", "submittedAt": iso(NOW - 60)}], "comments": []}
        reviews = lambda: [c for c in self.fake.calls if REVIEWS % 1 in c]
        code, out, _ = self.tick([{**pr(1, draft=True), **approved}])
        self.assertIn("#1 ready for review\n", out)
        self.assertTrue(reviews())  # a draft is queued too: the gate decides
        code, out, _ = self.tick([{**pr(1), **approved}], at=NOW + 120)
        self.assertTrue(reviews())
        self.assertEqual(self.claude_runs(), [])

    def test_an_orphaned_tick_still_syncs_the_drafts(self):
        code, out, _ = self.tick([pr(1, draft=True)], orphaned=True)
        self.assertEqual(self.flips(), [["pr", "ready", "1"]])
        self.assertIn("#1 ready for review\n", out)

    def test_the_cheap_tick_asks_github_once_for_the_list_and_once_per_checked_pull_request(self):
        self.tick([pr(1), pr(2, draft=True)], tasks=["t1", "t2"])
        lists = [c for c in self.fake.calls if c[:5] == ["gh", "pr", "list", "--state", "open"] and factory.NOTICE_FIELDS in c]
        checks = [c for c in self.fake.calls if c[:3] == ["gh", "pr", "checks"] and not c[3].startswith("http")]  # not the watch's `ci-red-handover` reads
        self.assertEqual((len(lists), len(checks)), (2, 2))  # the cheap tick's list, and the loop's

    def test_a_draft_whose_lead_went_back_to_work_is_not_merged_even_when_approved(self):
        code, out, _ = self.merge("1", prs=[pr(1, draft=True)], state="working")
        self.assertEqual(code, 1)
        self.assertIn("#1 stopped: task t1 is in phase motion (declared working)", out)
        self.assertEqual(self.gh_mutations(), [])


class BaseMergedTests(unittest.TestCase):
    REPO = SimpleNamespace(root=ROOT, default="main", remote="origin",
                           git=lambda *a, path=None: factory.run(["git", *a], cwd=path))
    MERGED = {("gh", "pr", "list", "--head", "worktree-base"): (0, json.dumps([
        {"state": "MERGED", "url": "https://x/pull/5", "headRefOid": "z", "baseRefName": "main"}]), "")}

    def found(self, phase="motion", base="worktree-base", answers=None, oid="abc", ancestor=1, **kw):
        merge_commit = {"oid": oid} if oid else None
        p = pic(repo=self.REPO, gh=lambda kind, *a: {"mergeCommit": merge_commit},
                rows=[row("x", phase=phase, stacked_on=base, **kw)])
        self.fake = FakeRun({**(answers or self.MERGED), ("git", "merge-base"): (ancestor, "", "")})
        with mock.patch.object(factory, "run", self.fake):
            return check("base-merged", p)

    def test_fires_for_motion_and_blocked(self):
        for phase in ("motion", "blocked"):
            with self.subTest(phase):
                self.assertEqual(self.found(phase), [(
                    "x", "x", "its base worktree-base merged (https://x/pull/5): tell its lead to merge "
                    "origin/main and to open or retarget its pull request against main")])
        self.assertIn(["git", "merge-base", "--is-ancestor", "abc", "HEAD"], self.fake.calls)

    def test_fires_without_a_merge_commit_or_when_it_is_not_an_ancestor(self):
        self.assertEqual(len(self.found(oid=None)), 1)
        self.assertEqual(len(self.found(ancestor=128)), 1)

    def test_does_not_fire_once_the_worktree_has_the_merge_commit(self):
        self.assertEqual(self.found(ancestor=0), [])

    def test_does_not_fire_otherwise(self):
        open_base = {("gh", "pr", "list", "--head", "worktree-base"): (0, json.dumps([
            {"state": "OPEN", "url": "u", "headRefOid": "z", "baseRefName": "main"}]), "")}
        elsewhere = {("gh", "pr", "list", "--head", "worktree-base"): (0, json.dumps([
            {"state": "MERGED", "url": "u", "headRefOid": "z", "baseRefName": "dev"}]), "")}
        self.assertEqual(self.found("review"), [])
        self.assertEqual(self.found("settled"), [])
        self.assertEqual(self.found(answers=open_base), [])
        self.assertEqual(self.found(answers=elsewhere), [])
        self.assertEqual(self.found(base=None), [])
        self.assertEqual(self.found(pr_state="merged", pr_base="main"), [])
        self.assertEqual(self.found(pr_state="open", pr_base="main"), [])
        self.assertEqual(len(self.found(pr_state="open", pr_base="worktree-base")), 1)

    def test_an_unknown_base_state_is_not_evaluated(self):
        with self.assertRaises(factory.NotEvaluated):
            self.found(answers={("gh", "pr", "list"): (1, "", "boom")})


class SharedCodeTests(unittest.TestCase):
    def test_the_plugins_own_worktree_is_kept(self):
        with mock.patch.object(factory, "PLUGIN_ROOT", Path(f"{WT}/x/factory")):
            reason = factory.keep_rule(None, {"path": f"{WT}/x"}, [])[0]
        self.assertEqual(reason, "this factory runs from it; leads started by it load their plugin from there")

    def test_another_worktree_is_judged_as_before(self):
        with mock.patch.object(factory, "PLUGIN_ROOT", Path(f"{WT}/xy/factory")):
            reason = factory.keep_rule(None, {"path": f"{WT}/x", "branch": None}, [])[0]
        self.assertEqual(reason, "detached HEAD, no branch to judge")

    def test_collect_sets_stacked_on(self):
        for recorded, want in (("worktree-y\n", "worktree-y"), ("", None)):
            with self.subTest(recorded):
                answers = repo_answers([task_entry("x")], [], {
                    ("git", "status"): (0, "", ""), ("git", "rev-list"): (0, "0\t1\n", ""),
                    ("git", "log"): (0, f"{NOW} h\n", ""), ("gh",): (0, "[]", ""),
                    ("git", "config"): (0, recorded, "")})
                code, out, _, _ = invoke(["status", "--json"], answers)
                self.assertEqual(json.loads(out)["rows"][0]["stacked_on"], want)


V = factory.STACKS_VERSION
MERGE_ASYNC = "repos/{owner}/{repo}/pulls/3/merge-async"
PUT = ("gh", "api", "-H", V, "-i", "-X", "PUT", MERGE_ASYNC)
POLL = ("gh", "api", "-H", V, f"{MERGE_ASYNC}/u-1")
OK = (0, "", "")
ACCEPTED = (0, 'HTTP/2.0 202 Accepted\n\n{"status":"pending","details":{"message":"Merge request enqueued.","uuid":"u-1"}}', "")
BEHIND_TEXT = "4 of 4 required status checks are expected."
CLONE_STEPS = (("git", "clone"), ("gh", "stack", "checkout"), ("gh", "stack", "view"), ("gh", "stack", "rebase"),
               ("gh", "stack", "push"))


def async_status(status, message=None, **details):
    return 0, json.dumps({"status": status, "details": {"message": message, **details}}), ""


def clone_answers(names=("worktree-t1", "worktree-t2", "worktree-t3")):
    """What the script's clone and `gh stack` say when the stack rebases cleanly (real shapes, made-up shas)."""
    answers = {
        ("git", "remote", "get-url"): (0, "https://x/r.git\n", ""), ("git", "clone"): OK,
        ("gh", "stack", "checkout"): OK, ("gh", "stack", "rebase"): OK, ("gh", "stack", "push"): OK,
        ("gh", "stack", "view", "--json"): raw({"trunk": "main", "currentBranch": names[-1], "branches": [
            {"name": n, "head": SHA, "base": "b-0", "pr": {"number": i + 1, "state": "OPEN"}} for i, n in enumerate(names)]}),
        ("git", "merge-base", "origin/main"): (0, "base-0\n", ""), ("git", "merge-base", SHA): (0, "base-1\n", ""),
        ("git", "merge-base", "sha-2"): (0, "base-2\n", ""),
        ("git", "log", "-p"): (0, "diff\n", ""), ("git", "patch-id"): (0, "p1 c1\n", ""),
    }
    for i, n in enumerate(names):
        answers[("git", "ls-remote", "origin", f"refs/heads/{n}")] = (0, f"sha-{i + 1}\trefs/heads/{n}\n", "")
        answers[("git", "rev-parse", f"refs/remotes/origin/{n}")] = (0, f"sha-{i + 1}\n", "")
        answers[("git", "rev-parse", f"refs/heads/{n}")] = (0, f"new-{i + 1}\n", "")
    return answers


class StackMergeTests(World):
    """The bottom of an open GitHub stack: one `merge-async` call on the top of its longest landable prefix; a rebase of that
    prefix when GitHub refuses it as behind."""

    def stacked(self, *argv, prs=None, reviews=None, extra=None, **kw):
        prs = prs or [pr(1), pr(2, base="worktree-t1", sha="sha-2"), pr(3, base="worktree-t2", sha="sha-3")]
        answers, sessions, slugs = self.world(prs, **{k: kw.pop(k) for k in list(kw) if k in (
            "checks", "mergeable", "state", "tasks", "local")})
        answers[("git", "log")] = lambda: (0, f"{NOW} sha-{Path(self.fake.dirs[-1]).name[1:]}\n", "")  # task tN's head is sha-N
        answers[("gh", "api", "-H", V, f"{factory.STACKS}?pull_request=1")] = raw([
            {"id": 7, "number": 7, "open": True, "pull_requests": [{"number": p["number"], "state": "open"} for p in prs]}])
        answers[PUT] = ACCEPTED
        answers[POLL] = [async_status("pending"), async_status("pending"), async_status("merged", sha="m-1")]
        answers[("git", "remote", "get-url")] = (0, "https://x/r.git\n", "")
        for login, permission in {"andrei": "admin", "dev": "write"}.items():
            answers[("gh", "api", f"repos/{{owner}}/{{repo}}/collaborators/{login}/permission")] = raw({"permission": permission})
        for p in prs:
            n = p["number"]
            answers[("gh", "pr", "view", str(n), "--json", factory.PR_FIELDS)] = raw(p)
            answers[("gh", "pr", "view", str(n), "--json", "headRefOid,state")] = raw({"headRefOid": p["headRefOid"], "state": "OPEN"})
            answers[("gh", "api", "--paginate", "--slurp", REVIEWS % n)] = raw([(reviews or {}).get(n, [review(n=n, sha=f"sha-{n}")])])
            answers[("gh", "api", "--paginate", "--slurp", COMMENTS % n)] = raw([[]])
            answers[("gh", "api", "--paginate", "--slurp", EVENTS % n)] = raw([[]])
        answers.update(clone_answers())
        answers.update(extra or {})
        self.kinds = []
        real = factory.merge_one

        def spy(*a, **k):
            self.kinds.append(real(*a, **k))
            return self.kinds[-1]
        with mock.patch.object(factory, "merge_one", spy):
            return self.cli("merge", *argv, answers=answers, sessions=sessions, entries=slugs)

    def count(self, *prefix):
        return sum(c[:len(prefix)] == list(prefix) for c in self.fake.calls)

    def landing(self, n):
        """The answers of a `merge-async` call on #n that merges."""
        path = MERGE_ASYNC.replace("pulls/3", f"pulls/{n}")
        return {(*PUT[:-1], path): ACCEPTED, (*POLL[:-1], f"{path}/u-1"): async_status("merged")}

    def puts(self):
        """(path, sha) of every `merge-async` call."""
        return [(c[len(PUT) - 1], c[len(PUT) + 1]) for c in self.fake.calls if c[:len(PUT) - 1] == list(PUT[:-1])]

    def merged(self):
        return [r["pr"] for r in self.queued() if r["step"] == "merged"]

    def nothing_started_but_the_call(self):
        self.assertEqual([self.count("git", "clone"), self.count("gh", "stack")], [0, 0])
        self.assertEqual(self.gh_mutations(), [])

    def nothing_started(self):
        """No PUT, no clone, no `gh stack` command, no `gh pr` mutation."""
        self.assertEqual([self.count(*p) for p in (PUT, ("git", "clone"), ("gh", "stack"))], [0, 0, 0])
        self.assertEqual(self.gh_mutations(), [])

    def test_a_clean_stack_lands_whole_with_one_call_on_its_top_and_the_whole_stack_counts_as_merged(self):
        code, out, _ = self.stacked("1")
        self.assertEqual(code, 0)
        put = next(c for c in self.fake.calls if c[:len(PUT)] == list(PUT))
        self.assertEqual(put[len(PUT):], ["-f", "sha=sha-3", "-f", "merge_method=merge", "-f", "merge_action=direct_merge"])
        self.assertEqual((self.count(*PUT), self.count(*POLL)), (1, 3))
        self.assertEqual((self.count("gh", "pr", "merge"), self.count("gh", "api", "-H", V, "-i", "-X", "POST")), (0, 0))
        self.assertEqual([out.count(f"#{n} merged https://x/pull/{n}\n") for n in (1, 2, 3)], [1, 1, 1])
        self.assertEqual([r["pr"] for r in self.queued() if r["step"] == "merged"], [1, 2, 3])
        self.assertEqual(self.count("git", "clone"), 0)

    def test_a_bottom_lands_alone_when_the_member_above_it_is_not_on_top_of_it_and_would_conflict_in_a_rebase(self):
        code, out, _ = self.stacked("1", extra={**self.landing(1), ("git", "merge-base", "--is-ancestor", "sha-1", "sha-2"): (1, "", ""),
                                                ("gh", "stack", "rebase"): (3, "", "CONFLICT in a.txt\n"), POLL: async_status("failed")})
        self.assertEqual(code, 0)
        self.assertEqual(self.puts(), [("repos/{owner}/{repo}/pulls/1/merge-async", "sha=sha-1")])
        self.nothing_started_but_the_call()
        self.assertEqual([out.count(f"#{n} merged") for n in (1, 2, 3)], [1, 0, 0])
        self.assertEqual(self.merged(), [1])

    def test_the_clean_after_a_stack_merge_removes_the_members_in_a_real_repository(self):
        """The merge is faked as above; `run_clean` is the real one, over the merged-stack repository of the end-to-end tests."""
        e = test_factory.EndToEndTests()
        e.setUp()
        self.addCleanup(e.doCleanups)
        self.addCleanup(os.chdir, os.getcwd())
        listing, real_run, real_clean = e.merged_stack(), factory.run, factory.run_clean

        def clean_there():
            with mock.patch.object(factory, "run", real_run), mock.patch.dict(os.environ, {**e.env, "FAKE_PR": listing}):
                os.chdir(e.repo)
                return real_clean()
        with mock.patch.object(factory, "run_clean", clean_there):
            code, out, err = self.stacked("1")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(e.git("branch", "--list", "mts-*"), "")
        self.assertEqual(e.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def queued(self):
        return [{k: v for k, v in r.items() if k != "ts"} for r in self.records("queue")]

    def test_every_member_named_is_merged_once(self):
        code, out, _ = self.stacked("1", "2", "3")
        self.assertEqual((code, self.count(*PUT)), (0, 1))
        self.assertEqual([out.count(f"#{n} merged") for n in (1, 2, 3)], [1, 1, 1])

    def test_a_failed_call_that_is_not_behind_stops_with_its_text_and_rebases_nothing(self):
        for text in (BEHIND_TEXT, "At least 1 approving review is required by reviewers with write access.",
                     "Stack needs to be rebased: PR #166's branch is not a linear descendant of PR #165's branch."):
            with self.subTest(text):
                self.setUp()
                code, out, _ = self.stacked("1", extra={POLL: async_status("failed", text)})
                self.assertEqual(code, 1)
                self.assertIn(f"#1 stopped: merge-async on #3 failed: {text}\n", out)
                self.assertEqual(self.kinds, [("merge", f"merge-async on #3 failed: {text}")])
                self.assertEqual([self.count("git", "clone"), self.count("gh", "stack")], [0, 0])

    def test_a_refused_sha_stops_without_a_poll(self):
        body = '{"status":"failed","details":{"message":"Pull request head branch was modified."}}'
        code, out, _ = self.stacked("1", extra={PUT: (1, f"HTTP/2.0 400 Bad Request\n\n{body}", "gh: HTTP 400")})
        self.assertEqual(code, 1)
        self.assertEqual(self.kinds, [("merge", "merge-async on #3: Pull request head branch was modified.")])
        self.assertEqual(self.count(*POLL), 0)

    def test_a_call_still_pending_at_the_bound_stops_pending_with_its_uuid(self):
        with mock.patch.object(factory, "STACK_WAIT", 6):
            code, out, _ = self.stacked("1", extra={POLL: async_status("pending")})
        self.assertEqual(code, 1)
        self.assertEqual(self.kinds, [("pending", "merge-async on #3 was accepted and has not finished (u-1)")])
        self.assertEqual(self.count(*POLL), 3)
        self.assertEqual([r for r in self.queued() if r["step"] == "merged"], [])

    def test_a_member_that_fails_the_gate_is_left_out_and_the_prefix_below_it_lands(self):
        red = [{"name": "test", "bucket": "fail"}]
        cases = {
            "unapproved": dict(reviews={2: []}),
            "red": dict(checks={1: GREEN, 2: red, 3: GREEN}),
            "not handed over": dict(state={"t1": "handed-over", "t2": "working", "t3": "handed-over"}),
            "base chain": dict(prs=[pr(1), pr(2, base="main", sha="sha-2"), pr(3, base="worktree-t2", sha="sha-3")]),
            "approval unreadable": dict(extra={("gh", "api", "--paginate", "--slurp", REVIEWS % 2): (1, "[]", "unexpected end of JSON input")}),
            "no check where none is required": dict(checks={1: GREEN, 2: NO_CHECKS, 3: GREEN}, extra=RULES_NONE),
        }
        for label, kw in cases.items():
            with self.subTest(label):
                self.setUp()
                kw["extra"] = {**self.landing(1), **kw.get("extra", {})}
                code, out, _ = self.stacked("1", **kw)
                self.assertEqual(code, 0)
                self.assertEqual(self.puts(), [("repos/{owner}/{repo}/pulls/1/merge-async", "sha=sha-1")])
                self.assertEqual(self.merged(), [1])
                self.assertEqual([out.count(f"#{n} merged") for n in (1, 2, 3)], [1, 0, 0])
                self.nothing_started_but_the_call()

    def test_a_member_above_a_failing_one_is_left_out_with_it(self):
        code, out, _ = self.stacked("1", reviews={3: []}, extra=self.landing(2))
        self.assertEqual((code, self.puts()), (0, [("repos/{owner}/{repo}/pulls/2/merge-async", "sha=sha-2")]))
        self.assertEqual(self.merged(), [1, 2])

    def test_a_bottom_that_fails_the_gate_stops_with_its_own_reason(self):
        code, out, _ = self.stacked("1", checks={1: [{"name": "test", "bucket": "fail"}], 2: GREEN, 3: GREEN})
        self.assertEqual(code, 1)
        self.assertEqual(self.kinds, [("ci", "failed or cancelled checks: test")])
        self.nothing_started()

    def no_checks_behind(self, *argv, behind=True, checks=None, **kw):
        """The bottom (or the member `checks` names) has no checks, the rules require one, and the bottom is (not) on
        top of the default branch."""
        extra = {("git", "merge-base", "--is-ancestor", "origin/main"): (1 if behind else 0, "", ""), **RULES_REQUIRE, **kw.pop("extra", {})}
        return self.stacked(*argv, checks=checks or {1: NO_CHECKS, 2: GREEN, 3: GREEN}, extra=extra, **kw)

    def test_a_stack_with_no_checks_that_is_behind_is_rebased_to_start_them(self):
        code, out, _ = self.no_checks_behind("1")
        self.assertEqual([self.count(*s) for s in CLONE_STEPS], [1, 1, 1, 1, 1])
        self.assertEqual(self.count("gh", "stack", "rebase", "--downstack", "worktree-t3"), 1)
        self.assertEqual((self.count(*PUT), self.count("gh", "pr", "checks", "1")), (0, 1))
        self.assertEqual(self.kinds[0][0], "pending")
        self.assertIn("(behind)", self.kinds[0][1])

    def test_a_member_above_a_bottom_with_checks_that_has_none_is_left_out_and_nothing_is_rebased(self):
        self.no_checks_behind("1", checks={1: GREEN, 2: NO_CHECKS, 3: GREEN}, extra=self.landing(1))
        self.assertEqual(self.puts(), [("repos/{owner}/{repo}/pulls/1/merge-async", "sha=sha-1")])
        self.nothing_started_but_the_call()

    def test_a_stack_with_no_checks_that_is_not_behind_stops_ci_and_is_not_rebased(self):
        self.no_checks_behind("1", behind=False)
        self.assertEqual(self.kinds, [("ci", CHECKS_TO_COME)])
        self.nothing_started()

    def test_a_stack_with_no_checks_and_an_unapproved_member_above_rebases_the_prefix_below_it(self):
        self.no_checks_behind("1", reviews={3: []})
        self.assertEqual([self.count(*s) for s in CLONE_STEPS], [1, 1, 1, 1, 1])
        self.assertEqual(self.count("gh", "stack", "rebase", "--downstack", "worktree-t2"), 1)
        self.assertEqual([r["pr"] for r in self.queued() if r["step"] == "rebased"], [1, 2])
        self.assertEqual(self.kinds[0][0], "pending")

    def test_a_stack_whose_bottom_has_no_checks_and_is_unapproved_returns_the_stop_without_a_rebase(self):
        self.no_checks_behind("1", state={"t1": "working", "t2": "handed-over", "t3": "handed-over"})
        self.assertEqual(self.kinds[0][0], "handover")
        self.nothing_started()

    def test_a_dry_run_of_a_stack_with_no_checks_returns_the_stop_and_rebases_nothing(self):
        self.no_checks_behind("1", "--dry-run")
        self.assertEqual(self.kinds, [("ci", CHECKS_TO_COME)])
        self.nothing_started()

    def test_a_member_the_word_names_with_an_unnamed_unapproved_member_above_lands_alone(self):
        code, out, _ = self.stacked("1", reviews={2: []}, extra=self.landing(1))
        self.assertEqual((code, self.merged()), (0, [1]))
        self.assertEqual(self.puts(), [("repos/{owner}/{repo}/pulls/1/merge-async", "sha=sha-1")])

    def rebased(self, **kw):
        """A pass of a stack that GitHub refuses as behind: one clone, `checkout`, `rebase`, `push`."""
        extra = {("git", "merge-base", "--is-ancestor", "origin/main"): (1, "", ""),
                 POLL: async_status("failed", BEHIND_TEXT), **kw.pop("extra", {})}
        return self.stacked("1", extra=extra, **kw)

    def test_a_refusal_while_behind_rebases_pushes_once_and_never_says_behind_or_conflict(self):
        code, out, _ = self.rebased()
        self.assertEqual(code, 1)
        self.assertEqual([self.count(*s) for s in CLONE_STEPS], [1, 1, 1, 1, 1])
        self.assertEqual((self.count(*PUT), self.count("git", "merge", "--no-edit")), (1, 0))
        self.assertEqual(self.count("gh", "stack", "rebase", "--downstack", "worktree-t3"), 1)
        self.assertEqual(self.kinds, [("pending", "its stack was rebased onto main in this pass (behind): "
                                                  "it merges on a later pass, on green heads")])
        self.assertEqual([(r["pr"], r["head"], r["new"]) for r in self.queued() if r["step"] == "rebased"],
                         [(1, "sha-1", "new-1"), (2, "sha-2", "new-2"), (3, "sha-3", "new-3")])
        self.assertEqual([r for r in self.queued() if r["step"] == "merged"], [])

    def test_a_refusal_while_behind_rebases_only_the_prefix_that_was_called_and_accepts_more_branches_in_the_view(self):
        self.rebased(reviews={3: []}, extra={**self.landing(2), POLL[:-1] + (f"{MERGE_ASYNC.replace('pulls/3', 'pulls/2')}/u-1",): async_status("failed", BEHIND_TEXT)})
        self.assertEqual(self.count("gh", "stack", "rebase", "--downstack", "worktree-t2"), 1)
        self.assertEqual(self.count("gh", "stack", "push"), 1)
        self.assertEqual([(r["pr"], r["new"]) for r in self.queued() if r["step"] == "rebased"], [(1, "new-1"), (2, "new-2")])
        self.assertEqual(self.kinds[0][0], "pending")

    def test_a_remote_head_that_changed_stops_before_the_push(self):
        self.rebased(extra={("git", "ls-remote", "origin", "refs/heads/worktree-t1"): (0, "9999999999\trefs/heads/x\n", "")})
        self.assertEqual(self.kinds[0][0], "stack")
        self.assertIn("stack member #1: its remote head changed since its approval was checked (sha-1 -> 9999999); nothing pushed",
                      self.kinds[0][1])
        self.assertEqual((self.count("gh", "stack", "rebase"), self.count("gh", "stack", "push")), (1, 0))

    def test_a_diff_that_changed_in_the_bottom_stops_before_the_push(self):
        same, other = (0, "p1 c1\n", ""), (0, "p2 c2\n", "")
        code, out, _ = self.rebased(extra={("git", "patch-id"): [same, other]})
        self.assertEqual(self.kinds, [("stack", "stack member #1: its diff changed in the rebase; nothing pushed")])
        self.assertEqual((self.count("gh", "stack", "rebase"), self.count("git", "ls-remote"), self.count("gh", "stack", "push")), (1, 0, 0))

    def test_a_clone_whose_member_head_differs_from_the_checked_one_stops_before_the_rebase(self):
        self.rebased(extra={("git", "rev-parse", "refs/remotes/origin/worktree-t2"): (0, "other-2\n", "")})
        self.assertEqual(self.kinds, [("stack", "stack member #2: its head in the clone is not the one checked (sha-2 -> other-2)")])
        self.assertEqual(self.count("gh", "stack", "rebase"), 0)

    def test_a_member_that_moved_or_closed_during_the_pass_stops_pending_before_the_call(self):
        for label, seen in {"moved": {"headRefOid": "other-2", "state": "OPEN"}, "closed": {"headRefOid": "sha-2", "state": "MERGED"}}.items():
            with self.subTest(label):
                self.setUp()
                self.stacked("1", extra={("gh", "pr", "view", "2", "--json", "headRefOid,state"): raw(seen)})
                self.assertEqual(self.kinds, [("pending", "stack member #2: its head changed during the pass")])
                self.nothing_started()

    def test_a_draft_member_is_made_ready_before_the_call(self):
        self.stacked("1", prs=[pr(1), pr(2, base="worktree-t1", sha="sha-2", draft=True), pr(3, base="worktree-t2", sha="sha-3")],
                     extra={("gh", "api", "--paginate", "--slurp", EVENTS % 2): raw([[event("convert_to_draft", NOW - 30)]])})
        self.assertEqual(self.gh_mutations(), [["pr", "ready", "2"]])
        ready, put = (next(i for i, c in enumerate(self.fake.calls) if c[:len(p)] == list(p)) for p in (("gh", "pr", "ready"), PUT))
        self.assertLess(ready, put)

    def test_a_bottom_whose_base_is_not_the_default_branch_stops_stack(self):
        self.stacked("1", prs=[pr(1, base="develop"), pr(2, base="worktree-t1", sha="sha-2"), pr(3, base="worktree-t2", sha="sha-3")])
        self.assertEqual(self.kinds, [("stack", "its base develop is not main")])
        self.nothing_started()

    def test_a_member_that_is_not_open_in_the_stack_read_is_not_gated_or_called(self):
        read = ("gh", "api", "-H", V, f"{factory.STACKS}?pull_request=1")
        read_of = raw([{"id": 7, "number": 7, "open": True, "pull_requests": [
            {"number": 1, "state": "open"}, {"number": 2, "state": "open"}, {"number": 3, "state": "merged"}]}])
        two = MERGE_ASYNC.replace("pulls/3", "pulls/2")
        code, out, _ = self.stacked("1", extra={read: read_of, (*PUT[:-1], two): ACCEPTED,
                                                (*POLL[:-1], f"{two}/u-1"): async_status("merged")})
        put = next(c for c in self.fake.calls if c[:len(PUT)] == [*PUT[:-1], two])
        self.assertEqual(code, 0)
        self.assertIn("sha=sha-2", put)
        self.assertEqual([c for c in self.fake.calls if c[:3] in (["gh", "pr", "view"], ["gh", "pr", "checks"]) and c[3] == "3"], [])

    def test_a_stack_view_whose_first_branches_are_not_the_prefix_stops_before_the_rebase(self):
        for names in (["worktree-t1"], ["worktree-t2", "worktree-t1", "worktree-t3"], ["other", "worktree-t1", "worktree-t2", "worktree-t3"]):
            with self.subTest(names=names):
                view = raw({"trunk": "main", "branches": [{"name": n, "head": SHA, "base": "b"} for n in names]})
                self.rebased(extra={("gh", "stack", "view", "--json"): view})
                self.assertEqual(self.kinds[0][0], "stack")
                self.assertEqual((self.count("gh", "stack", "rebase"), self.count("gh", "stack", "push")), (0, 0))

    def test_a_conflict_in_the_rebase_is_kind_stack_and_pushes_nothing(self):
        self.rebased(extra={("gh", "stack", "rebase"): (3, "", "CONFLICT in a.txt\n")})
        self.assertEqual(self.kinds[0][0], "stack")
        self.assertIn("gh stack rebase failed (conflict), exit 3: CONFLICT in a.txt; nothing pushed", self.kinds[0][1])
        self.assertEqual(self.count("gh", "stack", "push"), 0)

    def test_a_conflict_above_the_bottom_rebases_the_bottom_alone_in_a_fresh_clone(self):
        self.rebased(extra={("gh", "stack", "rebase", "--downstack", "worktree-t3"): (3, "", "CONFLICT in a.txt\n")})
        self.assertEqual([self.count("gh", "stack", "rebase", "--downstack", n) for n in ("worktree-t3", "worktree-t1")], [1, 1])
        self.assertEqual((self.count("git", "clone"), self.count("gh", "stack", "push")), (2, 1))
        self.assertEqual(self.kinds[0][0], "pending")
        self.assertEqual([(r["pr"], r["new"]) for r in self.queued() if r["step"] == "rebased"], [(1, "new-1")])

    def test_a_conflict_in_the_bottom_too_stops_stack_after_one_retry(self):
        self.rebased(extra={("gh", "stack", "rebase"): (3, "", "CONFLICT in a.txt\n")})
        self.assertEqual(self.kinds[0][0], "stack")
        self.assertIn("gh stack rebase failed (conflict), exit 3: CONFLICT in a.txt; nothing pushed", self.kinds[0][1])
        self.assertEqual((self.count("gh", "stack", "rebase"), self.count("gh", "stack", "push")), (2, 0))

    def test_a_failure_that_is_no_conflict_stops_without_a_retry(self):
        self.rebased(extra={("gh", "stack", "rebase"): (1, "", "boom\n")})
        self.assertEqual(self.kinds[0][0], "stack")
        self.assertIn("gh stack rebase failed, exit 1: boom; nothing pushed", self.kinds[0][1])
        self.assertEqual((self.count("gh", "stack", "rebase"), self.count("gh", "stack", "push")), (1, 0))

    def test_a_diff_that_changed_in_an_upper_member_rebases_the_bottom_alone(self):
        same, other = (0, "p1 c1\n", ""), (0, "p2 c2\n", "")
        self.rebased(extra={("git", "patch-id"): [same, same, same, other, same]})
        self.assertEqual((self.count("gh", "stack", "rebase"), self.count("git", "clone"), self.count("gh", "stack", "push")), (2, 2, 1))
        self.assertEqual(self.kinds[0][0], "pending")
        self.assertEqual([r["pr"] for r in self.queued() if r["step"] == "rebased"], [1])

    def test_the_gh_stack_commands_get_the_identity_environment_and_a_closed_stdin(self):
        with mock.patch.object(factory, "identity_exports", lambda: ({"GH_TOKEN": "tok"}, None)):
            self.rebased()
        steps = [i for i, c in enumerate(self.fake.calls) if c[:2] == ["gh", "stack"] or c[:2] == ["git", "clone"]]
        self.assertEqual(len(steps), 5)
        for i in steps:
            self.assertEqual((self.fake.envs[i]["GH_TOKEN"], self.fake.inputs[i], self.fake.timeouts[i]), ("tok", "", 300))

    def test_a_dry_run_calls_nothing_and_says_what_would_merge(self):
        code, out, _ = self.stacked("1", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("#1 would merge\n", out)
        self.assertIn("#2 would merge with its stack\n", out)
        self.assertIn("#3 would merge with its stack\n", out)
        self.nothing_started()

    def test_a_dry_run_names_only_the_prefix_that_would_merge(self):
        code, out, _ = self.stacked("1", "--dry-run", extra={("git", "merge-base", "--is-ancestor", "sha-2", "sha-3"): (1, "", "")})
        self.assertEqual(code, 0)
        self.assertIn("#2 would merge with its stack\n", out)
        self.assertNotIn("#3", out)
        self.nothing_started()

    def test_a_rebased_stack_levels_each_members_worktree_right_after_the_push(self):
        """The pushed heads are not the worktrees' heads until `level` moves them: no tick may find them apart."""
        seen = []
        with mock.patch.object(factory, "level", lambda repo, row: seen.append((row["slug"], self.count("gh", "stack", "push")))):
            self.rebased()
        self.assertEqual(seen, [("t1", 1), ("t2", 1), ("t3", 1)])


class PatchIdTests(unittest.TestCase):
    """`diff_changed` against real git: a rebase onto a main edited next to a member's hunk is no change of its diff."""

    def git(self, *args):
        return subprocess.run(["git", "-C", self.dir, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    def write(self, name, **changed):
        (Path(self.dir) / name).write_text("".join(f"{changed.get(f'l{i}', f'l{i}')}\n" for i in range(1, 9)))

    def rebased(self):
        """(old, new) heads of a bottom that changes line 2, before and after a rebase onto a main that changes line 4
        and merges a side branch."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.git("init", "-q", "-b", "main")
        self.write("a.txt")
        self.git("add", "a.txt")
        self.git("commit", "-qm", "base")
        self.git("checkout", "-qb", "bottom")
        self.write("a.txt", l2="two")
        self.git("commit", "-qam", "bottom")
        old = self.git("rev-parse", "HEAD")
        self.git("checkout", "-qb", "side", "main")
        self.write("b.txt")
        self.git("add", "b.txt")
        self.git("commit", "-qm", "side")
        self.git("checkout", "-q", "main")
        self.write("a.txt", l4="four")
        self.git("commit", "-qam", "main")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "side")
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("checkout", "-q", "bottom")
        self.git("rebase", "-q", "main")
        return old

    def test_an_edit_of_the_base_next_to_a_hunk_is_no_change_of_the_diff(self):
        old = self.rebased()
        self.assertFalse(factory.diff_changed(self.dir, "main", [old], [self.git("rev-parse", "HEAD")], 0))

    def test_a_different_change_of_the_member_is_a_change_of_the_diff(self):
        old = self.rebased()
        self.write("a.txt", l2="other", l4="four")
        self.git("commit", "-qa", "--amend", "--no-edit")
        self.assertTrue(factory.diff_changed(self.dir, "main", [old], [self.git("rev-parse", "HEAD")], 0))

    def stack(self):
        """(old, new) heads of [bottom, upper] when the factory's merges are inside the members: the bottom merged main,
        the upper merged the bottom's later head; both rebased (which drops merge commits) onto a main that moved
        again, the upper `--onto` the new bottom, as `gh stack rebase` does."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.git("init", "-q", "-b", "main")
        self.write("a.txt")
        self.git("add", "a.txt")
        self.git("commit", "-qm", "base")
        self.git("checkout", "-qb", "bottom")
        self.write("a.txt", l2="two")
        self.git("commit", "-qam", "b1")
        self.git("checkout", "-q", "main")
        self.write("a.txt", l6="six")
        self.git("commit", "-qam", "m1")
        self.git("checkout", "-q", "bottom")
        self.git("merge", "-q", "--no-ff", "-m", "bottom takes main", "main")
        self.git("checkout", "-qb", "upper")
        (Path(self.dir) / "c.txt").write_text("c\n")
        self.git("add", "c.txt")
        self.git("commit", "-qm", "u1")
        self.git("checkout", "-q", "bottom")
        self.write("a.txt", l2="two", l3="three", l6="six")
        self.git("commit", "-qam", "b2")
        old_bottom = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "upper")
        self.git("merge", "-q", "--no-ff", "-m", "upper takes bottom", "bottom")
        old_upper = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.write("a.txt", l6="six", l8="eight")
        self.git("commit", "-qam", "m2")
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("rebase", "-q", "main", "bottom")
        new_bottom = self.git("rev-parse", "HEAD")
        self.git("rebase", "-q", "--onto", "bottom", old_bottom, "upper")
        return [old_bottom, old_upper], [new_bottom, self.git("rev-parse", "HEAD")]

    def test_members_with_merge_commits_rebased_cleanly_compare_unchanged(self):
        old, new = self.stack()
        self.assertEqual([factory.diff_changed(self.dir, "main", old, new, i) for i in (0, 1)], [False, False])

    def test_a_commit_slipped_into_the_upper_member_compares_changed(self):
        old, new = self.stack()
        (Path(self.dir) / "d.txt").write_text("d\n")
        self.git("add", "d.txt")
        self.git("commit", "-qm", "slipped")
        new[1] = self.git("rev-parse", "HEAD")
        self.assertEqual([factory.diff_changed(self.dir, "main", old, new, i) for i in (0, 1)], [False, True])


class StackLanderTests(unittest.TestCase):
    def test_a_pass_that_merged_a_stack_ends_and_releases_every_member_and_cleans_once(self):
        members = [{"number": n, "url": f"https://x/pull/{n}", "headRefName": f"worktree-t{n}"} for n in (1, 2, 3)]
        p = {"stacked": {1: members[1:]}}
        seen = []
        repo = SimpleNamespace(root=ROOT, tasks=[{"path": f"/w/t{n}", "branch": f"worktree-t{n}"} for n in (1, 2, 3)])
        out = io.StringIO()
        with mock.patch.multiple(factory, attempt=lambda *a: None, run_clean=lambda: seen.append("clean"),
                                 pull_main=lambda r: seen.append("pull"), read_lander=lambda r: {"unblocked": {}},
                                 end_priority=lambda r, slug, why: seen.append(("end", slug)),
                                 release_named=lambda r, pr, snap: seen.append(("release", pr["number"]))), \
                redirect_stdout(out):
            merged = factory.lander_pass(repo, None, p, members, [(members[0], None)], {})[0]
        self.assertTrue(merged)
        self.assertEqual(out.getvalue(), "".join(f"#{n} merged https://x/pull/{n}\n" for n in (1, 2, 3)))
        self.assertEqual(seen, [("end", "t1"), ("end", "t2"), ("end", "t3"), "clean", "pull",
                                ("release", 1), ("release", 2), ("release", 3)])


if __name__ == "__main__":
    unittest.main()

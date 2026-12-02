#!/usr/bin/env python3
"""Tests for gitscope: lane layout, ref parsing, and every view on a throwaway repository.

    python3 test_gitscope.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gitscope as g  # noqa: E402

ENV = {**os.environ, "GIT_AUTHOR_NAME": "Ada", "GIT_AUTHOR_EMAIL": "ada@example.invalid",
       "GIT_COMMITTER_NAME": "Ada", "GIT_COMMITTER_EMAIL": "ada@example.invalid",
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], env=ENV, check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo: str, path: str, text: str, msg: str) -> str:
    Path(repo, path).parent.mkdir(parents=True, exist_ok=True)
    Path(repo, path).write_text(text)
    git(repo, "add", path)
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


class LaneLayout(unittest.TestCase):
    def test_straight_line_stays_in_lane_zero(self):
        lay = g.assign_lanes([("c", ["b"]), ("b", ["a"]), ("a", [])])
        self.assertEqual([r["col"] for r in lay], [0, 0, 0])
        self.assertEqual(lay[0]["out"], [0])
        self.assertEqual(lay[2]["out"], [])

    def test_merge_opens_a_lane_and_fork_closes_it(self):
        # m merges b2 into a2; both come from base
        rows = [("m", ["a2", "b2"]), ("a2", ["base"]), ("b2", ["base"]), ("base", [])]
        lay = g.assign_lanes(rows)
        self.assertEqual(lay[0]["out"], [0, 1])          # merge feeds two lanes
        self.assertEqual(lay[1]["col"], 0)
        self.assertEqual(lay[1]["pass"], [1])            # side branch passes by
        self.assertEqual(lay[2]["col"], 1)
        self.assertEqual(lay[2]["out"], [0])             # joins the lane already waiting for base
        self.assertEqual(lay[3]["into"], [0])

    def test_two_tips_share_a_parent(self):
        lay = g.assign_lanes([("x", ["p"]), ("y", ["p"]), ("p", [])])
        self.assertEqual(lay[0]["col"], 0)
        self.assertEqual(lay[1]["col"], 1)
        self.assertEqual(lay[1]["out"], [0])
        self.assertEqual(lay[2]["into"], [0])

    def test_pass_through_lanes_never_move(self):
        rows = [("t1", ["a"]), ("t2", ["b"]), ("t3", ["c"]), ("a", []), ("b", []), ("c", [])]
        lay = g.assign_lanes(rows)
        self.assertEqual([r["col"] for r in lay], [0, 1, 2, 0, 1, 2])
        self.assertEqual(lay[4]["pass"], [2])


class RefParsing(unittest.TestCase):
    def test_kinds(self):
        refs = g.parse_refs("HEAD -> main, origin/main, origin/HEAD, tag: v1.0, feature/x", ("origin",))
        kinds = [(r["kind"], r["name"]) for r in refs]
        self.assertEqual(kinds, [("head", "HEAD"), ("branch", "main"), ("remote", "origin/main"),
                                 ("tag", "v1.0"), ("branch", "feature/x")])
        self.assertTrue(refs[1]["current"])

    def test_empty_months_are_kept_on_the_axis(self):
        months = g._fill_months({"2025-11": {"commits": 2, "added": 1, "deleted": 0},
                                 "2026-02": {"commits": 1, "added": 0, "deleted": 0}})
        self.assertEqual([m["month"] for m in months], ["2025-11", "2025-12", "2026-01", "2026-02"])
        self.assertEqual(months[1]["commits"], 0)

    def test_credentials_are_redacted(self):
        self.assertEqual(g._redact_url("https://user:tok@host/r.git"), "https://***@host/r.git")

    def test_remote_specs(self):
        self.assertEqual(g.parse_remote("me@srv:/srv/repo"), ("me@srv", None, "/srv/repo"))
        self.assertEqual(g.parse_remote("srv:code/x"), ("srv", None, "code/x"))
        self.assertEqual(g.parse_remote("ssh://me@srv:2222/~/x"), ("me@srv", "2222", "~/x"))
        self.assertEqual(g.parse_remote("ssh://srv/srv/repo"), ("srv", None, "/srv/repo"))
        for local in ("C:\\Users\\me\\repo", "C:/Users/me/repo", "./repo", "/srv/repo", "repo"):
            self.assertIsNone(g.parse_remote(local), local)

    def test_loopback_hosts_on_any_port(self):
        for host in ("127.0.0.1:8765", "localhost:9000", "LOCALHOST", "[::1]:8765"):
            self.assertTrue(g.LOOPBACK_HOST_RE.match(host), host)
        for host in ("evil.example", "127.0.0.1.evil.example:80", "localhost.evil:8765", ""):
            self.assertFalse(g.LOOPBACK_HOST_RE.match(host), host)


class OnARepository(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        r = cls.repo = cls.tmp.name
        git(r, "init", "-q", "-b", "main")
        cls.base = commit(r, "README.txt", "hello\n", "docs: start")
        git(r, "checkout", "-q", "-b", "feature/a")
        commit(r, "src/app.py", "print(1)\n", "feat(app): first")
        commit(r, "src/app.py", "print(2)\n", "fix(app): second")
        git(r, "checkout", "-q", "main")
        commit(r, "README.txt", "hello\nworld\n", "docs: more")
        git(r, "merge", "-q", "--no-ff", "feature/a", "-m", "Merge feature/a")
        git(r, "tag", "v1")
        git(r, "checkout", "-q", "-b", "wip")
        cls.wip = commit(r, "notes.md", "x\n", "chore: notes")
        git(r, "checkout", "-q", "main")
        Path(r, "untracked.txt").write_text("u")
        Path(r, "README.txt").write_text("changed\n")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_graph(self):
        data = g.load_graph(self.repo, 100)
        self.assertEqual(data["total"], 6)
        self.assertEqual(len(data["commits"]), 6)
        merge = next(c for c in data["commits"] if len(c["parents"]) == 2)
        self.assertEqual(len(merge["out"]), 2)
        self.assertGreaterEqual(data["lanes"], 2)
        names = {r["name"] for c in data["commits"] for r in c["refs"]}
        self.assertTrue({"main", "wip", "feature/a", "v1"} <= names)

    def test_commit_and_diff(self):
        c = g.load_commit(self.repo, self.wip)
        self.assertEqual(c["files"][0]["path"], "notes.md")
        self.assertEqual(c["files"][0]["status"], "A")
        self.assertEqual([b["name"] for b in c["branches"]], ["wip"])
        root = g.load_commit(self.repo, self.base)
        self.assertEqual(root["parents"], [])
        self.assertEqual(root["files"][0]["added"], 1)
        self.assertIn("+x", g.load_diff(self.repo, self.wip, "notes.md")["patch"])
        with self.assertRaises(g.GitError):
            g.load_commit(self.repo, "HEAD; rm -rf /")

    def test_overview(self):
        o = g.load_overview(self.repo)
        self.assertEqual(o["branch"], "main")
        self.assertEqual(o["status"]["summary"], {"modified": 1, "untracked": 1})
        self.assertEqual(o["counts"]["tags"], 1)
        self.assertEqual(o["default_branch"], "main")

    def test_branches(self):
        b = g.load_branches(self.repo)
        by = {x["name"]: x for x in b["branches"]}
        self.assertTrue(by["feature/a"]["merged"])
        self.assertEqual(by["wip"]["ahead"], 1)
        self.assertFalse(by["wip"]["merged"])
        self.assertEqual(b["tags"][0]["name"], "v1")

    def test_tree_and_file(self):
        tree = g.load_tree(self.repo)
        self.assertEqual(tree["files"], 2)  # README.txt, src/app.py on main
        src = next(k for k in tree["children"] if k["name"] == "src")
        self.assertEqual(src["children"][0]["churn"], 2)
        f = g.load_file(self.repo, "src/app.py")
        self.assertEqual(len(f["history"]), 2)
        self.assertEqual(f["owners"][0]["name"], "Ada")

    def test_stats(self):
        s = g.load_stats(self.repo)
        self.assertEqual(s["totals"]["commits"], 5)
        self.assertEqual(s["totals"]["merges"], 1)
        kinds = dict(s["kinds"])
        self.assertEqual(kinds["docs"], 2)
        self.assertEqual(kinds["merge"], 1)
        self.assertEqual(dict(s["scopes"])["app"], 2)
        self.assertEqual(sum(map(sum, s["punch"])), 5)

    def test_http(self):
        app = g.App(self.repo, 100)
        server = ThreadingHTTPServer(("127.0.0.1", 0), None)
        port = server.server_address[1]
        server.RequestHandlerClass = g.make_handler(app, port)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(base + "/") as r:
                self.assertIn(b"gitscope", r.read())
            for path in ("overview", "graph", "branches", "tree", "stats"):
                with urllib.request.urlopen(f"{base}/api/{path}") as r:
                    self.assertIsInstance(json.load(r), dict)
            with self.assertRaises(urllib.error.HTTPError) as bad:
                urllib.request.urlopen(base + "/api/commit?sha=zzz")
            self.assertEqual(bad.exception.code, 400)
            req = urllib.request.Request(base + "/api/overview", headers={"Host": "evil.example"})
            with self.assertRaises(urllib.error.HTTPError) as host:
                urllib.request.urlopen(req)
            self.assertEqual(host.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()


# Stands in for `ssh [-p N] -T host sh`: ignores the host and runs sh here, so the
# whole remote path (framing, quoting, stderr, heredoc input) is exercised.
FAKE_SSH = ["sh", "-c", "exec sh", "fake-ssh"]


class OverSsh(OnARepository):
    """Every view again, with git run through the ssh connection."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.local = cls.repo
        cls.repo = g.open_remote("me@srv", None, cls.local, ssh=FAKE_SSH)

    @classmethod
    def tearDownClass(cls):
        g.REMOTES.pop(cls.repo).close()
        super().tearDownClass()

    def test_remote_overview_names_the_host(self):
        o = g.load_overview(self.repo)
        self.assertEqual(o["host"], "me@srv")
        self.assertTrue(o["path"].startswith("me@srv:/"))
        self.assertEqual(o["in_progress"], [])

    def test_errors_and_missing_repository(self):
        with self.assertRaises(g.GitError):
            g.run_git(self.repo, "rev-parse", "--verify", "no-such-ref")
        self.assertTrue(g.run_git(self.repo, "rev-parse", "HEAD").strip())  # still connected
        with self.assertRaises(g.GitError):
            g.open_remote("me@srv", None, self.local + "/no such dir", ssh=FAKE_SSH)

    def test_reconnects_after_the_connection_drops(self):
        g.REMOTES[self.repo]._proc.kill()
        g.REMOTES[self.repo]._proc.wait()
        self.assertTrue(g.run_git(self.repo, "rev-parse", "HEAD").strip())


if __name__ == "__main__":
    unittest.main(verbosity=2)

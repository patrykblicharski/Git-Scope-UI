#!/usr/bin/env python3
"""gitscope -- a local, read-only browser view of a git repository.

Shows the commit topology (all branches, remotes and tags as a lane graph),
the file tree of HEAD with churn and last change, branches with ahead/behind
against the default branch, and statistics: activity by month, a weekday x
hour punch card, authors, conventional-commit kinds and scopes, hot files,
file types and the largest blobs ever committed.

Standard library only. The server listens on 127.0.0.1 and runs git
read-only (log, show, diff, ls-tree, for-each-ref, status ...).

The repository can also live on another machine: gitscope then keeps one ssh
connection open and runs the same git commands there. The server needs only
git and a POSIX sh, nothing gets installed on it.

    python3 gitscope.py                 # the repository in the current directory
    python3 gitscope.py --repo ~/code/x --port 8800 --no-browser
    python3 gitscope.py --repo user@server:/srv/git/project
    python3 gitscope.py --repo ssh://user@server:2222/srv/git/project
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import secrets
import shlex
import subprocess
import sys
import threading
import time
import webbrowser
from collections import Counter, defaultdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
INDEX_HTML = HERE / "index.html"

US = "\x1f"  # field separator in git --format output
RS = "\x1e"  # record separator

SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
CONVENTIONAL_RE = re.compile(r"^(?P<kind>[a-zA-Z]+)(?:\((?P<scope>[^)]*)\))?!?:\s")
DIFF_LIMIT = 400_000  # bytes of patch text sent to the browser
STATS_MAX_COMMITS = 50_000


class GitError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# git plumbing
# --------------------------------------------------------------------------


GIT_OPTS = ("-c", "core.quotepath=off", "-c", "color.ui=never")


def run_git(repo: str, *args: str, input_text: str | None = None, check: bool = True) -> str:
    """Run one git command in ``repo`` and return stdout as text."""
    remote = REMOTES.get(repo)
    if remote is not None:
        returncode, stdout, stderr = remote.git(args, input_text)
    else:
        proc = subprocess.run(
            ["git", "-C", repo, *GIT_OPTS, *args],
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        returncode, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
    if check and returncode != 0:
        raise GitError(stderr.strip() or f"git {' '.join(args)} failed ({returncode})")
    return stdout


def file_mtimes(repo: str, paths: list[str]) -> dict[str, int | None]:
    """Modification time of each path (None when it does not exist), here or on the ssh host."""
    remote = REMOTES.get(repo)
    if remote is not None:
        return remote.mtimes(paths)
    out: dict[str, int | None] = {}
    for path in paths:
        try:
            out[path] = int(os.stat(path).st_mtime)
        except OSError:
            out[path] = None
    return out


# --------------------------------------------------------------------------
# repositories on another machine, over one ssh connection
# --------------------------------------------------------------------------

SCP_LIKE_RE = re.compile(r"^(?P<host>(?:[^@/\\\s]+@)?[^@:/\\\s]{2,}):(?P<path>.*)$")


def parse_remote(spec: str) -> tuple[str, str | None, str] | None:
    """``ssh://[user@]host[:port]/path`` or ``[user@]host:path`` -> (host, port, path); None if local."""
    if spec.startswith("ssh://"):
        url = urlparse(spec)
        if not url.hostname:
            raise ValueError(f"no host in {spec}")
        host = f"{url.username}@{url.hostname}" if url.username else url.hostname
        path = url.path or "."
        if path.startswith("/~"):  # ssh://host/~/x means x in the home directory, as in git
            path = path[1:]
        return host, str(url.port) if url.port else None, path
    match = SCP_LIKE_RE.match(spec)
    if match and not os.path.exists(spec):
        return match["host"], None, match["path"] or "."
    return None


def _sh_path(path: str) -> str:
    """Quote a remote path for sh, keeping a leading ~ meaning the home directory."""
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(path[2:])
    return shlex.quote(path)


class SshRepo:
    """A repository on another machine. One ``ssh host sh`` stays open; every git
    command is written to it and its output is read back up to a random marker.
    Commands are serialised over the connection; it is reopened if it drops."""

    def __init__(self, host: str, port: str | None, path: str, ssh: list[str] | None = None) -> None:
        self.host, self.port, self.path = host, port, path
        self.ssh = ssh or ["ssh"]
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

    @property
    def label(self) -> str:
        return f"{self.host}:{self.path}"

    def _connect(self) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is not None:
            self._drop()  # ssh exited since the last command: open a new connection
        if self._proc is None:
            cmd = [*self.ssh, *(["-p", self.port] if self.port else []), "-T", self.host, "sh"]
            try:
                # stderr is inherited: ssh asks for passwords and host keys on the console
                self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
            except FileNotFoundError as exc:
                raise GitError(f"cannot run {self.ssh[0]}: {exc}") from exc
        return self._proc

    def _exec(self, command: str, input_text: str | None = None) -> tuple[int, str, str]:
        """Run one sh command in the repository directory: (exit code, stdout, stderr)."""
        mark = "gitscope-" + secrets.token_hex(12)
        if input_text is None:
            feed = " </dev/null\n"  # never let a command read the next ones from this stream
        else:
            feed = f" <<'{mark}'\n{input_text}{'' if input_text.endswith(chr(10)) else chr(10)}{mark}\n"
        body = f"{{ cd -- {_sh_path(self.path)} && {command}{feed}}}"
        # stdout goes straight through fd 3; stderr is captured and sent after the exit code
        script = (f"exec 3>&1; gitscope_err=$({body} 2>&1 1>&3 3>&-); gitscope_rc=$?; "
                  f"printf '\\n%s %s\\n%s\\n%s\\n' '{mark}' \"$gitscope_rc\" \"$gitscope_err\" '{mark}'\n")
        with self._lock:
            proc = self._connect()
            try:
                proc.stdin.write(script.encode())
                proc.stdin.flush()
                raw = self._read_until(proc, mark.encode())
            except (OSError, GitError) as exc:
                self._drop()
                raise GitError(f"ssh {self.host}: connection lost ({exc})") from exc
        stdout, _, tail = raw.partition(b"\n" + mark.encode() + b" ")
        code, _, err = tail.partition(b"\n")
        err = err[: -len(mark) - 2] if err.endswith(mark.encode() + b"\n") else err
        return int(code), stdout.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    @staticmethod
    def _read_until(proc: subprocess.Popen, mark: bytes) -> bytes:
        """Read until the closing marker: ``\\n<mark> <code>\\n<stderr>\\n<mark>\\n``."""
        buf = bytearray()
        start = b"\n" + mark + b" "
        end = b"\n" + mark + b"\n"
        found = -1
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                raise GitError("ssh exited")
            scan_from = max(0, len(buf) - len(start))
            buf += chunk
            if found < 0:
                found = buf.find(start, scan_from)
            if found >= 0 and buf.find(end, found + len(start)) >= 0:
                return bytes(buf)

    def git(self, args: tuple[str, ...], input_text: str | None = None) -> tuple[int, str, str]:
        return self._exec(shlex.join(["git", *GIT_OPTS, *args]), input_text)

    def mtimes(self, paths: list[str]) -> dict[str, int | None]:
        lines = " ".join(
            f"if [ -e {shlex.quote(p)} ]; then stat -c %Y {shlex.quote(p)} 2>/dev/null || "
            f"stat -f %m {shlex.quote(p)} 2>/dev/null || echo 0; else echo -; fi;" for p in paths)
        _, out, _ = self._exec("{ " + lines + " }")
        values = out.split()
        return {p: (int(v) if v.isdigit() else None) for p, v in zip(paths, values)}

    def _drop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            proc.kill()
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass
            proc.wait()

    def close(self) -> None:
        with self._lock:
            self._drop()


REMOTES: dict[str, SshRepo] = {}


def open_remote(host: str, port: str | None, path: str, ssh: list[str] | None = None) -> str:
    """Connect, resolve the repository top level and return the key that run_git understands."""
    conn = SshRepo(host, port, path, ssh)
    code, out, err = conn.git(("rev-parse", "--show-toplevel"))
    if code != 0:
        conn.close()
        raise GitError(err.strip() or f"{conn.label} is not a git repository")
    conn.path = out.strip() or path
    key = f"ssh://{conn.label}"
    REMOTES[key] = conn
    return key


def git_ok(repo: str, *args: str) -> str | None:
    """Like run_git, but None instead of an error (for optional facts)."""
    try:
        return run_git(repo, *args).strip()
    except GitError:
        return None


def state_key(repo: str) -> str:
    """A digest of every ref and HEAD: cached views are reused until it changes."""
    refs = run_git(repo, "for-each-ref", "--format=%(objectname) %(refname)")
    head = git_ok(repo, "rev-parse", "HEAD") or ""
    return hashlib.sha1((refs + head).encode()).hexdigest()


class Cache:
    """Results keyed by (view, arguments), dropped whenever the refs change."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key = ""
        self._data: dict[tuple, object] = {}

    def get(self, repo: str, name: tuple, compute):
        key = state_key(repo)
        with self._lock:
            if key != self._key:
                self._key, self._data = key, {}
            if name in self._data:
                return self._data[name]
        value = compute()
        with self._lock:
            if key == self._key:
                self._data[name] = value
        return value

    def clear(self) -> None:
        with self._lock:
            self._key, self._data = "", {}


# --------------------------------------------------------------------------
# commit graph
# --------------------------------------------------------------------------


def assign_lanes(rows: list[tuple[str, list[str]]]) -> list[dict]:
    """Lay commits (newest first, children before parents) out in lanes.

    Each lane holds the commit it is waiting for. For every row the result
    says where the node sits (``col``), which lanes pass straight through,
    which lanes end in this node (``into``: lanes of children that meet here)
    and which lanes leave it towards its parents (``out``). Lanes never move
    sideways, so a pass-through is a straight vertical line.
    """
    lanes: list[str | None] = []
    layout = []
    for sha, parents in rows:
        before = list(lanes)
        hits = [i for i, h in enumerate(lanes) if h == sha]
        if hits:
            col = hits[0]
        else:
            col = _free_slot(lanes)
        for i in hits:
            lanes[i] = None
        _ensure(lanes, col)

        out = []
        for k, parent in enumerate(dict.fromkeys(parents)):
            if parent in lanes:
                j = lanes.index(parent)  # another child already waits for it
            elif k == 0:
                j = col
                lanes[col] = parent
            else:
                j = _free_slot(lanes, start=col + 1)
                _ensure(lanes, j)
                lanes[j] = parent
            out.append(j)
        while lanes and lanes[-1] is None:
            lanes.pop()

        passing = [i for i, h in enumerate(before) if h is not None and h != sha]
        layout.append({"col": col, "pass": passing, "into": hits, "out": out})
    return layout


def _free_slot(lanes: list[str | None], start: int = 0) -> int:
    for i in range(start, len(lanes)):
        if lanes[i] is None:
            return i
    return max(len(lanes), start)


def _ensure(lanes: list[str | None], index: int) -> None:
    while len(lanes) <= index:
        lanes.append(None)


def parse_refs(decoration: str, remotes: tuple[str, ...] = ()) -> list[dict]:
    """``HEAD -> main, origin/main, tag: v1`` -> typed labels."""
    refs = []
    for part in filter(None, (p.strip() for p in decoration.split(","))):
        if part.startswith("HEAD -> "):
            refs.append({"kind": "head", "name": "HEAD"})
            part = part[len("HEAD -> "):]
            refs.append({"kind": "branch", "name": part, "current": True})
        elif part == "HEAD":
            refs.append({"kind": "head", "name": "HEAD"})
        elif part.startswith("tag: "):
            refs.append({"kind": "tag", "name": part[5:]})
        elif part.endswith("/HEAD"):
            continue
        else:
            refs.append({"kind": "branch", "name": part, "current": False})
    for ref in refs:
        if ref["kind"] == "branch" and ref["name"].split("/", 1)[0] in remotes:
            ref["kind"] = "remote"
    return refs


def remote_names(repo: str) -> tuple[str, ...]:
    return tuple((git_ok(repo, "remote") or "").split())


def load_graph(repo: str, limit: int) -> dict:
    remotes = remote_names(repo)
    fmt = US.join(["%H", "%P", "%an", "%ae", "%at", "%s", "%D"]) + RS
    out = run_git(
        repo, "log", "--branches", "--remotes", "--tags", "HEAD",
        "--date-order", f"--max-count={limit}", f"--format={fmt}",
    )
    commits = []
    for record in out.split(RS):
        record = record.strip("\n")
        if not record:
            continue
        sha, parents, name, email, at, subject, deco = record.split(US)
        commits.append({
            "sha": sha,
            "parents": parents.split(),
            "author": name,
            "email": email,
            "time": int(at),
            "subject": subject,
            "refs": parse_refs(deco, remotes),
        })
    layout = assign_lanes([(c["sha"], c["parents"]) for c in commits])
    for commit, lay in zip(commits, layout):
        commit.update(lay)
    width = max((max([c["col"], *c["pass"], *c["out"]]) for c in commits), default=0) + 1
    total = int(git_ok(repo, "rev-list", "--count", "--branches", "--remotes", "--tags", "HEAD") or 0)
    return {"commits": commits, "lanes": width, "total": total, "limit": limit}


def load_commit(repo: str, sha: str) -> dict:
    if not SHA_RE.match(sha):
        raise GitError("not a commit id")
    fmt = US.join(["%H", "%P", "%an", "%ae", "%at", "%cn", "%ce", "%ct", "%D", "%B"])
    head = run_git(repo, "show", "--no-patch", f"--format={fmt}", sha)
    full, parents, an, ae, at, cn, ce, ct, deco, body = head.split(US, 9)
    parents = parents.split()
    if parents:
        numstat = run_git(repo, "diff", "--numstat", "-M", parents[0], full)
        status = run_git(repo, "diff", "--name-status", "-M", parents[0], full)
    else:
        numstat = run_git(repo, "diff-tree", "--root", "--no-commit-id", "-r", "--numstat", full)
        status = run_git(repo, "diff-tree", "--root", "--no-commit-id", "-r", "--name-status", full)
    files = _merge_numstat(numstat, status)
    contains = run_git(repo, "branch", "-a", "--contains", full, "--format=%(refname)")
    branches = [{"name": r.split("/", 2)[2], "remote": r.startswith("refs/remotes/")}
                for r in contains.split() if r.startswith("refs/") and not r.endswith("/HEAD")]
    tags = run_git(repo, "tag", "--contains", full)
    return {
        "sha": full,
        "parents": parents,
        "author": an, "email": ae, "time": int(at),
        "committer": cn, "committer_email": ce, "commit_time": int(ct),
        "refs": parse_refs(deco, remote_names(repo)),
        "message": body.strip(),
        "files": files,
        "added": sum(f["added"] or 0 for f in files),
        "deleted": sum(f["deleted"] or 0 for f in files),
        "branches": branches[:40],
        "tags": tags.split()[:20],
        "merge_diff_note": "against the first parent" if len(parents) > 1 else "",
    }


def _merge_numstat(numstat: str, status: str) -> list[dict]:
    states = []
    for line in status.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            states.append((parts[0][:1], parts[-1], parts[1] if len(parts) == 3 else None))
    files = []
    for idx, line in enumerate(numstat.splitlines()):
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added, deleted, path = parts[0], parts[1], parts[2]
        state, new_path, old_path = states[idx] if idx < len(states) else ("M", path, None)
        files.append({
            "path": new_path,
            "old_path": old_path,
            "status": state,
            "added": None if added == "-" else int(added),
            "deleted": None if deleted == "-" else int(deleted),
            "binary": added == "-",
        })
    return files


def load_diff(repo: str, sha: str, path: str) -> dict:
    if not SHA_RE.match(sha):
        raise GitError("not a commit id")
    parents = run_git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]
    if parents:
        text = run_git(repo, "diff", "-M", parents[0], sha, "--", path)
    else:
        text = run_git(repo, "show", "--format=", sha, "--", path)
    truncated = len(text) > DIFF_LIMIT
    return {"patch": text[:DIFF_LIMIT], "truncated": truncated}


# --------------------------------------------------------------------------
# overview
# --------------------------------------------------------------------------


def default_branch(repo: str) -> str | None:
    ref = git_ok(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if ref:
        return ref
    for name in ("main", "master", "trunk", "develop"):
        if git_ok(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"):
            return name
    return git_ok(repo, "branch", "--show-current")


def load_overview(repo: str) -> dict:
    top = run_git(repo, "rev-parse", "--show-toplevel").strip()
    git_dir = run_git(repo, "rev-parse", "--absolute-git-dir").strip()
    branch = git_ok(repo, "branch", "--show-current") or ""
    head = git_ok(repo, "log", "-1", f"--format=%H{US}%s{US}%an{US}%at")
    head_info = None
    if head:
        sha, subject, author, at = head.split(US)
        head_info = {"sha": sha, "subject": subject, "author": author, "time": int(at)}

    upstream = git_ok(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    ahead = behind = None
    if upstream:
        counts = git_ok(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}")
        if counts:
            ahead, behind = (int(x) for x in counts.split())

    markers = (("merge", "MERGE_HEAD"), ("rebase", "rebase-merge"), ("rebase", "rebase-apply"),
               ("cherry-pick", "CHERRY_PICK_HEAD"), ("revert", "REVERT_HEAD"), ("bisect", "BISECT_LOG"))
    mtimes = file_mtimes(repo, [posixpath.join(git_dir, f) for f in ("FETCH_HEAD", *(m[1] for m in markers))])
    last_fetch = mtimes[posixpath.join(git_dir, "FETCH_HEAD")]

    status = _parse_status(run_git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all"))

    stashes = []
    for line in (git_ok(repo, "stash", "list", f"--format=%gd{US}%at{US}%gs") or "").splitlines():
        ref, at, msg = line.split(US, 2)
        stashes.append({"ref": ref, "time": int(at), "message": msg})

    remotes: dict[str, dict] = {}
    for line in (git_ok(repo, "remote", "-v") or "").splitlines():
        parts = line.split()
        if len(parts) >= 3:
            remotes.setdefault(parts[0], {})[parts[2].strip("()")] = _redact_url(parts[1])

    worktrees = []
    current: dict = {}
    for line in (git_ok(repo, "worktree", "list", "--porcelain") or "").splitlines() + [""]:
        if not line:
            if current:
                worktrees.append(current)
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value or True

    objects = {}
    for line in (git_ok(repo, "count-objects", "-v") or "").splitlines():
        key, _, value = line.partition(":")
        objects[key.strip()] = value.strip()

    reflog = []
    for line in (git_ok(repo, "reflog", "-n", "25", "--date=unix", f"--format=%h{US}%gd{US}%gs") or "").splitlines():
        short, selector, subject = line.split(US, 2)
        when = re.search(r"\{(\d+)\}", selector)
        reflog.append({"sha": short, "time": int(when.group(1)) if when else None, "action": subject})

    counts = {
        "commits_head": int(git_ok(repo, "rev-list", "--count", "HEAD") or 0),
        "commits_all": int(git_ok(repo, "rev-list", "--count", "--all") or 0),
        "branches": len((git_ok(repo, "for-each-ref", "refs/heads", "--format=x") or "").split()),
        "remote_branches": len([r for r in (git_ok(repo, "for-each-ref", "refs/remotes", "--format=%(refname)") or "").split() if not r.endswith("/HEAD")]),
        "tags": len((git_ok(repo, "tag") or "").split()),
        "tracked_files": len((git_ok(repo, "ls-files") or "").splitlines()),
        "authors": len((git_ok(repo, "shortlog", "-sne", "HEAD") or "").splitlines()),
    }
    first = git_ok(repo, "log", "--reverse", "--format=%at", "--max-parents=0", "HEAD")
    first_time = int(first.split()[0]) if first else None

    remote = REMOTES.get(repo)
    return {
        "path": f"{remote.host}:{top}" if remote else top,
        "name": posixpath.basename(top.rstrip("/")) or top,
        "host": remote.host if remote else None,
        "git_dir": git_dir,
        "branch": branch,
        "detached": not branch,
        "head": head_info,
        "default_branch": default_branch(repo),
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "last_fetch": last_fetch,
        "status": status,
        "stashes": stashes,
        "remotes": remotes,
        "worktrees": worktrees,
        "objects": objects,
        "reflog": reflog,
        "counts": counts,
        "first_commit": first_time,
        "git_version": (git_ok(repo, "--version") or "").replace("git version ", ""),
        "in_progress": list(dict.fromkeys(
            name for name, f in markers if mtimes[posixpath.join(git_dir, f)] is not None)),
    }


def _redact_url(url: str) -> str:
    """Never show credentials embedded in a remote URL."""
    return re.sub(r"(://)[^/@]+@", r"\1***@", url)


def _parse_status(raw: str) -> dict:
    entries = raw.split("\0")
    files = []
    i = 0
    while i < len(entries):
        item = entries[i]
        i += 1
        if len(item) < 4:
            continue
        x, y, path = item[0], item[1], item[3:]
        old = None
        if x in "RC":
            old = entries[i] if i < len(entries) else None
            i += 1
        files.append({"x": x, "y": y, "path": path, "old_path": old})
    summary = Counter()
    for f in files:
        if f["x"] == "?":
            summary["untracked"] += 1
            continue
        if f["x"] not in " ?":
            summary["staged"] += 1
        if f["y"] not in " ?":
            summary["modified" if f["y"] != "D" else "deleted"] += 1
        if "U" in (f["x"], f["y"]):
            summary["conflicts"] += 1
    return {"files": files[:500], "total": len(files), "summary": dict(summary)}


# --------------------------------------------------------------------------
# branches and tags
# --------------------------------------------------------------------------


def load_branches(repo: str) -> dict:
    base = default_branch(repo)
    fmt = US.join([
        "%(refname)", "%(refname:short)", "%(objectname)", "%(*objectname)", "%(creatordate:unix)",
        "%(authorname)", "%(*authorname)", "%(subject)", "%(upstream:short)", "%(upstream:track)",
        "%(HEAD)", "%(objecttype)",
    ])
    out = run_git(repo, "for-each-ref", f"--format={fmt}", "refs/heads", "refs/remotes", "refs/tags")
    branches, tags = [], []
    for line in out.splitlines():
        (refname, short, obj, peeled, created, author, tag_author, subject,
         upstream, track, is_head, objtype) = line.split(US)
        if refname.endswith("/HEAD"):
            continue
        item = {
            "name": short,
            "sha": peeled or obj,
            "time": int(created) if created else None,
            "author": author or tag_author,
            "subject": subject,
        }
        if refname.startswith("refs/tags/"):
            item["annotated"] = objtype == "tag"
            tags.append(item)
            continue
        item.update({
            "remote": refname.startswith("refs/remotes/"),
            "current": is_head == "*",
            "upstream": upstream,
            "track": track.strip("[]"),
        })
        if base and short != base:
            counts = git_ok(repo, "rev-list", "--left-right", "--count", f"{base}...{obj}")
            if counts:
                behind, ahead = (int(x) for x in counts.split())
                item["ahead"], item["behind"] = ahead, behind
                item["merged"] = ahead == 0
        branches.append(item)
    branches.sort(key=lambda b: b["time"] or 0, reverse=True)
    tags.sort(key=lambda t: t["time"] or 0, reverse=True)
    return {"base": base, "branches": branches, "tags": tags}


# --------------------------------------------------------------------------
# file tree
# --------------------------------------------------------------------------


def file_history_facts(repo: str) -> tuple[Counter, dict[str, int], dict[str, Counter]]:
    """Per path on HEAD's history: number of commits, last change, authors."""
    out = run_git(repo, "log", "HEAD", "--no-renames", f"--max-count={STATS_MAX_COMMITS}",
                  f"--format={RS}%at{US}%an", "--name-only")
    churn: Counter = Counter()
    last: dict[str, int] = {}
    authors: dict[str, Counter] = defaultdict(Counter)
    for record in out.split(RS):
        if not record.strip():
            continue
        lines = record.strip("\n").split("\n")
        at, author = lines[0].split(US, 1)
        for path in lines[1:]:
            if not path:
                continue
            churn[path] += 1
            last.setdefault(path, int(at))
            authors[path][author] += 1
    return churn, last, authors


def load_tree(repo: str) -> dict:
    listing = run_git(repo, "ls-tree", "-r", "-l", "-z", "HEAD")
    churn, last, _ = file_history_facts(repo)
    root: dict = {"name": "", "type": "dir", "children": {}}
    for entry in filter(None, listing.split("\0")):
        meta, path = entry.split("\t", 1)
        mode, kind, _sha, size = meta.split()
        node = root
        parts = path.split("/")
        for part in parts[:-1]:
            node = node["children"].setdefault(part, {"name": part, "type": "dir", "children": {}})
        node["children"][parts[-1]] = {
            "name": parts[-1],
            "type": "submodule" if kind == "commit" else ("link" if mode == "120000" else "file"),
            "size": int(size) if size.isdigit() else 0,
            "churn": churn.get(path, 0),
            "last": last.get(path),
        }
    _finish_dir(root)
    return root


def _finish_dir(node: dict) -> None:
    kids = list(node["children"].values())
    for kid in kids:
        if kid["type"] == "dir":
            _finish_dir(kid)
    node["size"] = sum(k.get("size", 0) for k in kids)
    node["files"] = sum(k.get("files", 1) if k["type"] == "dir" else 1 for k in kids)
    node["churn"] = sum(k.get("churn", 0) for k in kids)
    node["last"] = max((k["last"] for k in kids if k.get("last")), default=None)
    node["children"] = sorted(kids, key=lambda k: (k["type"] != "dir", k["name"].lower()))


def load_file(repo: str, path: str) -> dict:
    fmt = US.join(["%H", "%an", "%at", "%s"])
    log = run_git(repo, "log", "--follow", "--max-count=200", f"--format={fmt}", "--numstat", "HEAD", "--", path)
    history = []
    for line in log.splitlines():
        if US in line:
            sha, author, at, subject = line.split(US, 3)
            history.append({"sha": sha, "author": author, "time": int(at), "subject": subject,
                            "added": 0, "deleted": 0})
        elif line.strip() and history:
            parts = line.split("\t")
            if len(parts) >= 3 and parts[0].isdigit():
                history[-1]["added"] += int(parts[0])
                history[-1]["deleted"] += int(parts[1])

    owners: Counter = Counter()
    lines_total = 0
    size = git_ok(repo, "cat-file", "-s", f"HEAD:{path}")
    if size and int(size) < 2_000_000:
        blame = run_git(repo, "blame", "--line-porcelain", "HEAD", "--", path, check=False)
        for line in blame.splitlines():
            if line.startswith("author "):
                owners[line[7:]] += 1
                lines_total += 1
    return {
        "path": path,
        "history": history,
        "owners": [{"name": n, "lines": c} for n, c in owners.most_common(12)],
        "lines": lines_total,
        "size": int(size) if size else None,
    }


# --------------------------------------------------------------------------
# statistics
# --------------------------------------------------------------------------


def load_stats(repo: str) -> dict:
    fmt = RS + US.join(["%H", "%an", "%at", "%ad", "%P", "%s"])
    out = run_git(repo, "log", "HEAD", f"--max-count={STATS_MAX_COMMITS}", "--no-renames",
                  "--date=format:%Y-%m|%u|%H|%Y-%m-%d", f"--format={fmt}", "--numstat")
    months: dict[str, dict] = defaultdict(lambda: {"commits": 0, "added": 0, "deleted": 0})
    punch = [[0] * 24 for _ in range(7)]
    authors: dict[str, dict] = {}
    kinds: Counter = Counter()
    scopes: Counter = Counter()
    days: set[str] = set()
    merges = commits = added_total = deleted_total = 0
    sizes: list[int] = []

    for record in out.split(RS):
        if not record.strip():
            continue
        lines = record.strip("\n").split("\n")
        sha, author, at, ad, parents, subject = lines[0].split(US, 5)
        month, weekday, hour, day = ad.split("|")
        commits += 1
        days.add(day)
        if len(parents.split()) > 1:
            merges += 1
        added = deleted = 0
        for line in lines[1:]:
            parts = line.split("\t")
            if len(parts) >= 3 and parts[0].isdigit():
                added += int(parts[0])
                deleted += int(parts[1])
        months[month]["commits"] += 1
        months[month]["added"] += added
        months[month]["deleted"] += deleted
        punch[int(weekday) - 1][int(hour)] += 1
        a = authors.setdefault(author, {"name": author, "commits": 0, "added": 0, "deleted": 0,
                                        "first": int(at), "last": int(at)})
        a["commits"] += 1
        a["added"] += added
        a["deleted"] += deleted
        a["first"] = min(a["first"], int(at))
        a["last"] = max(a["last"], int(at))
        added_total += added
        deleted_total += deleted
        if len(parents.split()) <= 1:
            sizes.append(added + deleted)
        m = CONVENTIONAL_RE.match(subject)
        if m:
            kinds[m.group("kind").lower()] += 1
            for scope in filter(None, (s.strip() for s in (m.group("scope") or "").split(","))):
                scopes[scope] += 1
        else:
            kinds["merge" if len(parents.split()) > 1 else "(free text)"] += 1

    churn, last, file_authors = file_history_facts(repo)
    tracked = set(run_git(repo, "ls-files").splitlines())
    hot = [{"path": p, "commits": c, "authors": len(file_authors[p]), "last": last.get(p)}
           for p, c in churn.most_common(400) if p in tracked][:25]

    ext: dict[str, dict] = defaultdict(lambda: {"files": 0, "bytes": 0})
    largest = []
    for entry in filter(None, run_git(repo, "ls-tree", "-r", "-l", "-z", "HEAD").split("\0")):
        meta, path = entry.split("\t", 1)
        size = meta.split()[3]
        if not size.isdigit():
            continue
        name = path.rsplit("/", 1)[-1]
        key = name.rsplit(".", 1)[-1].lower() if "." in name.lstrip(".") else "(none)"
        ext[key]["files"] += 1
        ext[key]["bytes"] += int(size)
        largest.append((int(size), path))
    largest.sort(reverse=True)

    sizes.sort()
    streak = _longest_streak(days)
    return {
        "totals": {
            "commits": commits,
            "merges": merges,
            "authors": len(authors),
            "added": added_total,
            "deleted": deleted_total,
            "active_days": len(days),
            "longest_streak": streak,
            "median_change": sizes[len(sizes) // 2] if sizes else 0,
            "p90_change": sizes[int(len(sizes) * 0.9)] if sizes else 0,
        },
        "months": _fill_months(months),
        "punch": punch,
        "authors": sorted(authors.values(), key=lambda a: a["commits"], reverse=True),
        "kinds": kinds.most_common(),
        "scopes": scopes.most_common(30),
        "hot_files": hot,
        "extensions": sorted(({"ext": k, **v} for k, v in ext.items()), key=lambda e: e["bytes"], reverse=True)[:20],
        "largest_files": [{"path": p, "size": s} for s, p in largest[:15]],
        "largest_blobs": largest_blobs(repo),
    }


def _fill_months(months: dict[str, dict]) -> list[dict]:
    """Every month from the first to the last, empty ones included, so the time axis is honest."""
    if not months:
        return []
    keys = sorted(months)
    y, m = map(int, keys[0].split("-"))
    end = tuple(map(int, keys[-1].split("-")))
    out = []
    while (y, m) <= end:
        key = f"{y:04d}-{m:02d}"
        out.append({"month": key, **months.get(key, {"commits": 0, "added": 0, "deleted": 0})})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _longest_streak(days: set[str]) -> int:
    import datetime as dt
    ordered = sorted(dt.date.fromisoformat(d) for d in days)
    best = run = 0
    prev = None
    for day in ordered:
        run = run + 1 if prev and (day - prev).days == 1 else 1
        best = max(best, run)
        prev = day
    return best


def largest_blobs(repo: str, top: int = 15) -> list[dict]:
    """The biggest file versions anywhere in history -- where repository weight comes from."""
    objects = run_git(repo, "rev-list", "--objects", "--all")
    batch = run_git(repo, "cat-file", "--batch-check=%(objecttype) %(objectname) %(objectsize) %(rest)",
                    input_text=objects)
    seen = []
    for line in batch.splitlines():
        parts = line.split(" ", 3)
        if len(parts) >= 3 and parts[0] == "blob":
            seen.append((int(parts[2]), parts[3] if len(parts) > 3 else "", parts[1]))
    seen.sort(reverse=True)
    tracked = set(run_git(repo, "ls-files").splitlines())
    return [{"path": p, "size": s, "sha": sha, "in_head": p in tracked} for s, p, sha in seen[:top]]


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


class App:
    def __init__(self, repo: str, limit: int) -> None:
        self.repo = repo
        self.limit = limit
        self.cache = Cache()

    def route(self, path: str, query: dict[str, list[str]]):
        q = {k: v[0] for k, v in query.items()}
        repo = self.repo
        if path == "/api/overview":
            return load_overview(repo)
        if path == "/api/graph":
            limit = max(50, min(int(q.get("limit", self.limit)), 20_000))
            return self.cache.get(repo, ("graph", limit), lambda: load_graph(repo, limit))
        if path == "/api/commit":
            return self.cache.get(repo, ("commit", q["sha"]), lambda: load_commit(repo, q["sha"]))
        if path == "/api/diff":
            return load_diff(repo, q["sha"], q["path"])
        if path == "/api/branches":
            return self.cache.get(repo, ("branches",), lambda: load_branches(repo))
        if path == "/api/tree":
            return self.cache.get(repo, ("tree",), lambda: load_tree(repo))
        if path == "/api/file":
            return self.cache.get(repo, ("file", q["path"]), lambda: load_file(repo, q["path"]))
        if path == "/api/stats":
            return self.cache.get(repo, ("stats",), lambda: load_stats(repo))
        if path == "/api/refresh":
            self.cache.clear()
            return {"ok": True}
        return None


LOOPBACK_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$", re.IGNORECASE)


def make_handler(app: App, port: int):
    # Only loopback names are accepted (a DNS-rebinding guard). Any port is fine, so
    # the page also works through `ssh -L 9000:127.0.0.1:8765 server` from another machine.

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quiet unless asked
            if os.environ.get("GITSCOPE_LOG"):
                super().log_message(fmt, *args)

        def do_GET(self):  # noqa: N802 (http.server API)
            if not LOOPBACK_HOST_RE.match(self.headers.get("Host") or ""):
                return self._send(HTTPStatus.FORBIDDEN, b"forbidden host", "text/plain")
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                return self._send(HTTPStatus.OK, INDEX_HTML.read_bytes(), "text/html; charset=utf-8")
            if not url.path.startswith("/api/"):
                return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
            started = time.perf_counter()
            try:
                data = app.route(url.path, parse_qs(url.query))
                if data is None:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "unknown endpoint"})
            except (GitError, KeyError, ValueError) as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:  # pragma: no cover - surfaced in the UI
                return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})
            self._json(HTTPStatus.OK, data, elapsed=time.perf_counter() - started)

        def _json(self, status, data, elapsed: float | None = None):
            body = json.dumps(data, separators=(",", ":")).encode()
            extra = {"Server-Timing": f"git;dur={elapsed * 1000:.0f}"} if elapsed is not None else {}
            self._send(status, body, "application/json", extra)

        def _send(self, status, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local read-only browser view of a git repository: topology, file tree, branches, statistics.")
    parser.add_argument("--repo", default=".",
                        help="repository path (default: current directory), or one on another machine: "
                             "[user@]host:path or ssh://[user@]host[:port]/path")
    parser.add_argument("--ssh", default=os.environ.get("GITSCOPE_SSH", "ssh"),
                        help="ssh program and options for remote repositories (default: ssh, or $GITSCOPE_SSH)")
    parser.add_argument("--port", type=int, default=8765, help="port on 127.0.0.1 (default 8765, 0 = any free)")
    parser.add_argument("--limit", type=int, default=1000, help="commits drawn in the graph at first (default 1000)")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    args = parser.parse_args(argv)

    try:
        remote = parse_remote(args.repo)
    except ValueError as exc:
        print(f"gitscope: {exc}", file=sys.stderr)
        return 2
    if remote:
        ssh = shlex.split(args.ssh, posix=os.name != "nt")
        print(f"gitscope: connecting to {remote[0]} ...")
        try:
            repo = open_remote(*remote, ssh=ssh)
        except GitError as exc:
            print(f"gitscope: {args.repo}: {exc}", file=sys.stderr)
            return 2
    else:
        repo = os.path.abspath(os.path.expanduser(args.repo))
        try:
            repo = run_git(repo, "rev-parse", "--show-toplevel").strip()
        except (GitError, FileNotFoundError) as exc:
            print(f"gitscope: {repo} is not a git repository ({exc})", file=sys.stderr)
            return 2

    app = App(repo, args.limit)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), None)
    port = server.server_address[1]
    server.RequestHandlerClass = make_handler(app, port)
    url = f"http://127.0.0.1:{port}/"
    print(f"gitscope: {repo}\n          {url}   (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
        for conn in REMOTES.values():
            conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

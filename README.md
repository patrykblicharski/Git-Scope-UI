# Git-Scope-UI

**gitscope** is a local, read-only browser view of a git repository: the commit
topology of every branch, the file tree, branches against the default branch,
and statistics about the history.

It is one Python file and one HTML page. It needs Python 3.10+ and `git`, and
nothing else: no pip packages, no build step, no internet.

## Run

```bash
python3 gitscope.py --repo /path/to/your/repo
```

A browser tab opens at `http://127.0.0.1:8765/`. Stop it with Ctrl+C.

| Option | Meaning |
|---|---|
| `--repo PATH` | repository to show (default: the current directory) |
| `--port N` | port on 127.0.0.1 (default 8765, `0` picks a free one) |
| `--limit N` | commits drawn in the graph at first (default 1000; the page can raise it) |
| `--no-browser` | do not open a browser tab |

## What it shows

- **Overview** — commits, authors, branches, tags, tracked files, size on disk,
  age and last commit; where you are (branch, HEAD, upstream ahead/behind, last
  fetch); uncommitted changes; stashes, remotes and worktrees; recent HEAD
  movements from the reflog; a warning when a merge, rebase, cherry-pick,
  revert or bisect is in progress.
- **Graph** — all branches, remote branches and tags as a lane graph with their
  labels. Search by message, author, sha or branch (Enter jumps to the next
  match). Pick a commit to see its full message, parents, the branches and tags
  that contain it, its files with lines added and deleted, and the diff of any
  file.
- **Branches** — every branch with how far it is behind and ahead of the
  default branch, whether it is already merged, its last commit and its
  upstream; filters for local, remote and not merged; the tag list.
- **Files** — the tree of HEAD with size, number of commits that touched each
  file and its last change; sort by name, changes, size or date. Pick a file to
  see its history and who wrote its current lines.
- **Stats** — commits and lines added/deleted per month, a weekday × hour punch
  card, kinds of change and scopes from conventional-commit prefixes, authors,
  the most changed files, file types, the largest files in HEAD and the largest
  blobs ever committed (what makes a repository heavy).

Light and dark themes follow the system setting; the Theme button switches.
Refresh reloads everything; views are also recomputed by themselves whenever a
ref moves.

## Safety

- The server binds to `127.0.0.1` only and refuses requests whose `Host` header
  is not `127.0.0.1` or `localhost` on its port.
- It only runs read-only git commands (`log`, `show`, `diff`, `ls-tree`,
  `for-each-ref`, `status`, `blame`, …). Commit ids are validated before use and
  paths are passed after `--`.
- Credentials embedded in a remote URL are masked on the Overview page.

## Tests

```bash
python3 test_gitscope.py
```

They check the lane layout and run every view, plus the HTTP server, against a
throwaway repository built in a temporary folder.

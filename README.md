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
| `--repo PATH` | repository to show (default: the current directory); also `[user@]host:path` or `ssh://[user@]host[:port]/path` for one on another machine |
| `--ssh CMD` | ssh program and options for a remote repository (default `ssh`, or `$GITSCOPE_SSH`) |
| `--port N` | port on 127.0.0.1 (default 8765, `0` picks a free one) |
| `--limit N` | commits drawn in the graph at first (default 1000; the page can raise it) |
| `--no-browser` | do not open a browser tab |

## A repository on a server (e.g. from Windows)

gitscope can run on your own computer and show a repository that lives on
another machine. It opens one ssh connection and runs the same read-only git
commands there; the server needs only `git` and `sh`, nothing is installed or
written on it.

```bash
python3 gitscope.py --repo user@server:/srv/git/project
python3 gitscope.py --repo ssh://user@server:2222/srv/git/project
python3 gitscope.py --repo server:code/project      # relative to your home directory on the server
```

On Windows use `py` (or `python`) instead of `python3`, in PowerShell or cmd.
Windows 10 and 11 ship `ssh`; check with `ssh -V`. Python 3.10+ is the only
other thing gitscope needs there.

**Keys instead of passwords.** ssh asks for a password or a host-key
confirmation in the console where gitscope runs, and asks again if the
connection drops. With a key it just connects. Once, in PowerShell:

```powershell
ssh-keygen -t ed25519
type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh user@server "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
```

A host alias, port, user or key goes in `C:\Users\<you>\.ssh\config` (or
`~/.ssh/config`) as usual, and then `--repo myserver:/srv/git/project` works:

```
Host myserver
    HostName server.example.com
    User user
    Port 2222
    IdentityFile ~/.ssh/id_ed25519
```

Other ssh options can go in `--ssh`, e.g. `--ssh "ssh -i C:\keys\work"`.

Every git command is one round trip over the connection, so on a slow link the
Overview (about 25 commands) takes a moment; the other views are cached until a
ref moves.

**Or run gitscope on the server** and forward its port. On the server
(it needs Python 3.10+ there):

```bash
python3 gitscope.py --repo /srv/git/project --no-browser
```

and on your computer, then open `http://localhost:8765/`:

```bash
ssh -N -L 8765:127.0.0.1:8765 user@server
```

Any local port works (`-L 9000:127.0.0.1:8765` → `http://localhost:9000/`).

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
  is not `127.0.0.1`, `localhost` or `[::1]` (on any port, so ssh tunnels work).
- A remote repository is reached only through ssh with your own keys and
  config; gitscope never opens a port on the server or listens on the network.
- It only runs read-only git commands (`log`, `show`, `diff`, `ls-tree`,
  `for-each-ref`, `status`, `blame`, …). Commit ids are validated before use and
  paths are passed after `--`.
- Credentials embedded in a remote URL are masked on the Overview page.

## Tests

```bash
python3 test_gitscope.py
```

They check the lane layout and run every view, plus the HTTP server, against a
throwaway repository built in a temporary folder, and then all of it again
through the ssh connection code (with `sh` standing in for `ssh`).

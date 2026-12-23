<!-- Generated from lib/cli-helpers/agent-instructions.md.in by make agent-instructions. -->

# Working agreements

- Never run `git commit` or `git push` unless I explicitly say "push", "commit", "PR" or "MR". Report the work as uncommitted and do not offer to commit it.
- Always run `code-review --print uncommitted` to review changes you made. Run it directly as a standalone command, without shell wrappers, redirections, pipes, or command chaining. Fix the findings and rerun the review until it reports no issues. Never start another review from a review worker.
- Always respond in English, even when working on German repositories or with German labels.
- Always use clickable Markdown links with full URLs for PRs, MRs, pipelines, CI runs and jobs, issues, work items, commits, and GitHub or GitLab repositories. For example, use [owner/repo#123](https://github.com/owner/repo/pull/123). Resolve URLs from the Git remote, `gh`, or `glab` before replying.

## Code review

`code-review` is a local reviewer CLI that runs independent reviews in parallel. Use `--print` to get the report on stdout without the interactive menu.

```text
code-review [--deep] [--print] [full | base [BRANCH] | uncommitted | commit [SHA]]
```

- `uncommitted` covers staged, unstaged, and untracked changes.
- `base [BRANCH]` compares against the given branch. Omitting the branch or passing `default` selects the default branch.
- `commit [SHA]` reviews a single commit, defaulting to `HEAD`.
- `full` reviews the whole repository.
- `--deep` uses the deep review models.

Without a target, the command reviews uncommitted changes first. With a clean tree, it reviews the whole repository on the default branch and compares against the default branch elsewhere.

# Remote hosts (sshush)

Use [sshush](https://github.com/dgrieser/sshush) (`~/workspace/dgrieser/sshush`) for hosts that need my password or second factor. I grant the login and `sshush.service` holds the connection. See `sshush --help` for details.

- Run `sshush ask DESTINATION [-- SSH OPTIONS]` to get a ticket. It returns an open connection's ticket immediately or waits for me to run `sshush grant` in my terminal. The default wait is 300 seconds, adjustable with `--wait`. If it times out, tell me and ask again later. The request stays open. Never log in yourself or run `grant`.
- Run commands with `sshush open TICKET COMMAND`. The remote command runs in tmux, falling back to screen or direct execution. A session survives a lost connection, combines stdout and stderr, and receives no stdin. Use `sshush open --direct TICKET COMMAND` for stdin or separate streams, including pipes and `sh -s < script`.
- Exit status 255 means the connection is unavailable. The service reconnects under the same ticket. `open` waits 60 seconds by default (`--wait`), and `ask` waits longer. Check requests and connections with `sshush status`. If it says `needs your login`, tell me to run `grant`.
- If the connection drops mid-command, read `output` and `status` from `~/.cache/sshush/<id>` on the host before retrying. The path is printed on stderr when the command starts.
- For `scp`, `rsync -e`, or scripts that call `ssh`, pass `-o ControlPath="$(sshush path TICKET)"` to SSH.
- Never `close` a connection unless I ask.

# Git worktrees

Use `git-worktree` from `~/workspace/dgrieser/dev-helpers` (installed in `/usr/local/bin`) instead of raw `git worktree add` or `remove`. It mirrors paths under `$WORKSPACE` (`~/workspace`) in `$WORKSPACE_WORKTREE/<relative path>/<branch>` (`~/workspace.worktree` by default). For repositories elsewhere in `$HOME`, it uses `$WORKSPACE_WORKTREE/home.dir/<path under $HOME>/<branch>`.

Run these commands from any worktree of the repository or pass `-w <dir>`. Always specify the command and, for branch operations, `-b <branch>` to avoid interactive pickers that require a TTY.

- `git-worktree add -b <branch>` adds a worktree and prints its path. It refuses a branch already checked out elsewhere.
- `git-worktree add -b <branch> -c [-B origin/<base>] [--no-fetch]` creates a missing branch without prompting. `-c` (`--create`) uses the specified base or the default remote branch and fetches the base first unless given `--no-fetch`.
- `git-worktree add --isolate -b <branch>` creates a separate, writable clone at the tip of an existing local branch, even when checked out elsewhere. It prints the clone's path, excludes uncommitted changes and reuses the clone on repeat calls.
- Run `git pull` inside the clone to update it from the branch's configured upstream, or from the original local branch if it has no upstream. The clone's `origin` has pushes disabled.
- `git-worktree list` shows all worktrees, main tree first, and marks isolated, prunable and unregistered entries. Use `list --isolate` for isolated worktrees only.
- Use `git-worktree go --isolate -b <branch>` and `git-worktree delete --isolate -b <branch>` for isolated worktrees. Without `--isolate`, branch lookups select the regular worktree. Deletion also protects local commits and refs in the clone.
- `git-worktree go -b <branch>` prints an existing worktree's path. Change into the printed directory or use absolute paths. The tool cannot change the calling shell's directory.
- `git-worktree delete -b <branch>` removes the worktree and prints the main tree path. Omitting `-b` removes the current linked or isolated worktree. Never delete a worktree with uncommitted changes without asking me.
- `git-worktree move-to-main` moves staged, unstaged, and untracked changes from the current linked or isolated worktree to the main tree. The main tree must be clean.

After a merge from a linked worktree, `git-mr` or `git-pr` removes that worktree unless it has uncommitted changes and checks out the target branch in the main tree. The hook in `shell/dev-helpers.bash` moves shells left in a removed worktree back to the main tree at the next prompt.

# Attribution

Never credit Claude Code or the model used in PRs, MRs, issues, work items, or commit messages. Omit generated-by notices and AI `Co-Authored-By` trailers.

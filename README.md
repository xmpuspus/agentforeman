![AgentForeman logo: a hard hat over three dots, with the middle dot in green](https://raw.githubusercontent.com/xmpuspus/agentforeman/main/docs/media/logo.svg)

# AgentForeman

Review waiting Claude Code and Codex requests in one local inbox on your Mac. See the proposed command or edit, redirect the agent and check what happened next.

![Review a diff, compare two requests, set a rule, send a note, inspect shared files and stop a session in the sample workspace.](https://raw.githubusercontent.com/xmpuspus/agentforeman/main/docs/media/showcase.gif)

Keep starting sessions in your terminal or editor. The page displays Claude Code sessions, subagents and split-pane teammates alongside recent Codex threads. The server uses the Python standard library and listens on your Mac. Try the demo without installing hooks.

## What needs a decision?

- Compare commands across projects. Approve only the calls you select. Later requests stay out of the batch.
- Deny a request with instructions, such as “Run the unit suite first and keep the branch local.”
- Check which hooks got your answer. A submission, a hook response and a tool result are separate events.
- Catch up on edits, failed calls, finished turns and possible conflicts.
- Watch which calls match a rule. Set a project or session and an expiry before you allow calls automatically.

## Install

With pipx:

```
pipx install agentforeman
```

With uv, without an install:

```
uvx agentforeman --open
```

From source:

```
git clone https://github.com/xmpuspus/agentforeman
cd agentforeman
python3 -m agentforeman --open
```

## Quick start

1. Try sample sessions first. The demo uses a temporary folder.

   ```
   agentforeman demo
   ```

   Open the link that it prints. Press `Ctrl+C` to stop the demo.

2. Watch your own sessions:

   ```
   agentforeman --open
   ```

   The page opens in your browser, and the browser stays signed in. To open it again later, or in another browser, run `agentforeman open`. Until you turn on the controls, the page only reads your sessions.

3. Turn on the controls, so you can approve, reply, steer, and stop from the page:

   ```
   agentforeman install
   ```

   The installer backs up existing settings and adds four Claude Code hook entries. Run `agentforeman install` again after upgrading, then `agentforeman doctor`. Reopen sessions if your client has not loaded the new hooks. Use `agentforeman uninstall` to remove them.

Review existing rules before enabling them. Older rules apply across projects.

### Provider coverage

| Source | What you can see | What you can do |
| --- | --- | --- |
| Claude files and [agent list](https://code.claude.com/docs/en/agent-view#list-sessions-as-json) | Live work, questions, waits, transcript activity and context | Open the original client for a dialog without a local request |
| [Claude hooks](https://code.claude.com/docs/en/hooks) | Waiting requests, reply availability, receipts and linked results | Review supported commands and edits, reply to a waiting turn, steer, stop and configure rules |
| Codex history | Recent local threads and projects | Read history |
| [Codex hooks](https://developers.openai.com/codex/hooks/) | Recent events and available exit codes | Optionally review Bash and apply_patch requests |

Codex hooks are experimental. The automated checks use isolated provider fixtures. They cannot show whether your client loaded or trusted a hook. Use a persistent installation for hooks. A temporary environment can disappear.

```
agentforeman install-codex
agentforeman doctor
```

Restart Codex and inspect the commands in `/hooks`. Trust them only after reviewing them. To opt into decisions, run `agentforeman install-codex --approvals`, restart and review the updated commands.

Supported requests wait up to 90 seconds while the local server is available. Unsupported, incomplete and unanswered requests stay with Codex. Another hook can deny a call. Remove the entries with `agentforeman uninstall-codex`.

### Locations and diagnostics

The default port is 4320. Use `agentforeman --port 4330 --open` for another port. Keep the sign-in link from `agentforeman open --print` private. Use `--dry-open` to preview VS Code commands.

`serve` and `doctor` accept `--claude-dir`, `--codex-dir` and `--control-dir`. Defaults follow `CLAUDE_CONFIG_DIR` or `$HOME/.claude`, `CODEX_HOME` or `$HOME/.codex`, and `$HOME/.agentforeman`. Install and uninstall commands accept `--settings` and `--control-dir`. Use the same control directory throughout.


`agentforeman doctor --json` checks paths, installed hook files and settings without changing them. A matching configuration cannot prove a running client has loaded it. Use `agentforeman serve --no-agent-list` to skip the optional background call to `claude agents --json`.

## Features

### See which sessions wait for you

Needs attention counts decisions and affected sessions separately. Finished turns stay outside the decision queue. Check uncertain waits in the original client. The page shows stale data when collection fails and pauses decisions until it recovers.

### Approve or deny a tool call

Click **Review** to inspect the command or diff. Choose **Approve**, **Deny** or **Deny with instructions**. The agent can get up to 500 characters of feedback. Review unavailable or incomplete inputs in the original session. If someone answers there first, check the outcome before trying again.

![Review the proposed proration edit in the sample workspace.](https://raw.githubusercontent.com/xmpuspus/agentforeman/main/docs/media/hero.gif)

### Review similar calls

The same command prefix can hide different arguments or a second command. Compare each project and full input. Choose **Approve selected** to submit only the checked requests. Each request gets its own outcome.

![Review make eval in two projects and approve only the selected requests.](https://raw.githubusercontent.com/xmpuspus/agentforeman/main/docs/media/approve-similar.gif)

### Watch rule matches before you enable approvals

Choose **Create rule**. Check its scope and expiry. Keep observation on to record matches without approving them. Observation works even when automatic approval is off. Automatic rules can approve calls while the page is closed.


A batch does not count toward suggestions.

![Preview a suggested rule before enabling automatic rules.](https://raw.githubusercontent.com/xmpuspus/agentforeman/main/docs/media/rules.gif)

### Reply to a session

When a session ends its turn, its panel shows a reply box. Type your reply, then click **Send reply** or press `Cmd+Enter`. The session wakes up and reads your text.

### Steer a running agent

A running session, subagent, or teammate has a note box in its panel. The agent gets the note at its next tool call, as extra context, and keeps working. The panel shows when the note arrives. A chip such as "Repeating: Read config.toml x5" marks an agent that makes the same call again and again.

![A note to churn-model-7c says to use the staging data. The panel shows Delivered, and the next tool call backfills the March 9 features from staging.](https://raw.githubusercontent.com/xmpuspus/agentforeman/main/docs/media/steer.gif)

### Stop a subagent or a session

Each running subagent has a **Stop** button. A running session has the button **Stop session**. Click, then confirm within 4 seconds. The agent stops at its next tool call. A command that already runs keeps running until it ends.

![noc-copilot-c4 repeats one check of the alarm feed. Stop session, then Confirm stop, ends its turn at its next tool call, and its badge turns Idle.](https://raw.githubusercontent.com/xmpuspus/agentforeman/main/docs/media/stop.gif)

### Same-file guard

When two sessions edit one file, the Overview shows the file and both sessions. The guard warns the second session before its edit. On the Rules page, choose **Off**, **Warn**, or **Block**. The mode **Block** makes Claude Code ask you before such an edit.

![The Overview shows features/schema.sql, which two churn-model sessions edited. The panel of the second session shows that it read the file again after the warning.](https://raw.githubusercontent.com/xmpuspus/agentforeman/main/docs/media/guard.gif)

### Subagents and teammates

The Subagents page groups the last six hours of work by session. Each parent lists the agents it started. The page includes teammates in separate tmux panes.

![The Subagents page shows the gateway and redaction teammates, each in its own split pane, under their lead ai-landing-zone-6b.](https://raw.githubusercontent.com/xmpuspus/agentforeman/main/docs/media/teammates.gif)

### Session panel

Click a session row to open its panel. The panel shows a timeline of tool calls, a trace on one clock, the subagents, and the details. The button **Open in VS Code** brings the window of that session forward. The button **Open in Claude app** opens its Remote Control page on claude.ai.

### Search and keys

Search finds sessions by title, folder, message, file, command, or subagent. The project menu shows one project folder. Keys: `/` searches, `j` and `k` move, `Enter` opens, `o` opens VS Code, and `Esc` closes.

### Activity and Codex

The page **Activity** shows tool calls per minute for the last 30 minutes, with an event log. The page **Codex** lists Codex threads from the last 48 hours. The theme follows your system until you pick one. With **Alerts** on, a desktop alert shows when a session starts to wait for you.

## Check the result locally

Open a session’s **Details** to see the Git branch, revision and changed paths when available. Two worktrees with a common changed path may need a merge. The working tree does not show who made a change.

Run a check yourself in a trusted checkout. The command runs directly in the terminal. The browser cannot start it.

```
agentforeman check --name "Unit suite" -- python3 -m pytest -q tests
```

The latest check for that checkout records its name, revision, time and exit code. A different revision or a dirty working tree makes the evidence stale. A message reporting success is an agent’s account. A command exit code describes only that invocation.

The inbox keeps the latest 200 receipts. Each Codex session stores its latest event and up to 20 recent tool outcomes. The server drops these observations after 24 hours of inactivity. Run `agentforeman clear-history` to delete receipts, observations and saved checks. This keeps rules, rule logs, pending controls, browser preferences and provider transcripts.


## Compared with other tools

[Claude Code agent view](https://code.claude.com/docs/en/agent-view) manages Claude sessions. [Codex review](https://developers.openai.com/codex/app/review/) focuses on changes in a Codex thread. [c9watch](https://github.com/minchenlee/c9watch) monitors agent activity across providers. AgentForeman focuses on reviewing specific requests in existing sessions and following their outcomes locally.

## Security

AgentForeman can approve tool calls, so it guards its own page:

- The server listens on `127.0.0.1` only. Other computers cannot connect.
- The page and its data open only with a sign-in link. Other accounts on your Mac cannot use them.
- The link holds a token from `$HOME/.agentforeman/token`, which only you can read. The token stays the same across restarts.
- The browser keeps the token in a cookie that page scripts cannot read.
- Each button also sends the token. The server refuses a request with a different host name or from another web site.
- No other page can show AgentForeman inside a frame.
- AgentForeman trusts other programs of the same macOS user. They can read the same files.
- Rules are off by default, and they fail closed.

[SECURITY.md](SECURITY.md) has the full threat model and tells you how to report a problem.

## The server reads local sessions

1. Claude Code writes one small file for each live session in `$HOME/.claude/sessions/`.
2. AgentForeman keeps the sessions whose process is still alive.
3. For each session, it reads the end of its transcript in `$HOME/.claude/projects/`, then only new lines.
4. It reads the subagent files of each session, and the team files of Agent Teams.
5. For Codex, it reads the thread tables in `$HOME/.codex` in read-only mode.
6. About every 1.5 seconds, the server sends any change to the open page.

The server writes to its control folder. The installer commands edit the selected provider settings. An unanswered hook leaves the decision with the original client. See [SPEC.md](SPEC.md) for the behavior contract.

## Requirements

- macOS. The tests do not cover Linux.
- Python 3.11 or later. Check with `python3 --version`.
- Claude Code.
- Codex is optional. The Codex page needs it.
- VS Code is optional. The button **Open in VS Code** needs it.

## Fix common problems

- **"Address already in use":** AgentForeman already runs. Run `agentforeman open`, or use `--port 4330`.
- **The page says "Open AgentForeman from your terminal":** run `agentforeman open`.
- **The sidebar says "Signed out":** someone deleted `$HOME/.agentforeman/token`. Run `agentforeman open`.
- **No sessions show:** start a Claude Code session, then wait two seconds.
- **Still no sessions:** check that `$HOME/.claude/sessions/` holds files.
- **Open in VS Code fails:** install VS Code in `/Applications`.
- **Open in VS Code still fails:** in VS Code, run "Shell Command: Install 'code' command in PATH".
- **The button says Terminal:** that session runs in a terminal, so switch to that terminal window.
- **The sidebar says Controls off:** run `agentforeman install`.
- **The sidebar says Controls outdated:** the hook changed in an update. Run `agentforeman install` again.
- If the reply box is missing, answer in the original session.
- **Approve does nothing:** someone answered in VS Code, the terminal, or the Claude app first.
- If the agent does not call another tool before the turn ends, the note expires.
- **A rule does not allow a call:** check that rules are on.
- **A rule still does not allow it:** a rule never matches a command that it cannot read safely.
- Some calls do not support **Create rule**. Review those calls individually.
- **Alerts stay off:** allow notifications for `127.0.0.1` in your browser, then click **Alerts off** again.
- **The first load is slow:** security software on some Macs scans each file that AgentForeman opens.
- **A hook seems to do nothing:** create the file `$HOME/.agentforeman/debug`, then read `$HOME/.agentforeman/hook.log`.

## Development

Every change starts in `SPEC.md`. [CONTRIBUTING.md](CONTRIBUTING.md) has the details.

```
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
python -m playwright install chromium
ruff check .
ruff format --check .
pytest -q
```

To record the GIFs again, install ffmpeg and run `python tools/record_gifs.py`. To record the one-minute tour, also install Pillow and run `python tools/record_showcase.py`.

## License

MIT. See [LICENSE](LICENSE).

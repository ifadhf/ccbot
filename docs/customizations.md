# CCBot customizations

Version `0.1.0+custom.11` extends `ifadhf/ccbot` at
`f2019b96081a0a7aa75a4478a1ef97c7a26ca84f` (`local-patches`). It supports private
groups for individual users and a shared group, with an independent Claude
session for each named Telegram topic.

The recovery update builds on commit
`6d834ca788f39be5c81564136adc9e33ce6034bd` from the earlier topics and files
branch.

## Install and configure

Install the `custom` branch using the same account that runs tmux and Claude
Code. Back up the existing state and transcripts, then stop
the bot before installing. The earlier topics and files branch contains version
4, without recovery.

```bash
git clone --branch custom https://github.com/ifadhf/ccbot.git
cd ccbot
uv tool install .
ccbot hook --install
```

Claude Code must already be installed and authenticated. Put the bot token and
allowed numeric Telegram user IDs in `~/.ccbot/.env` (or the directory selected
by `CCBOT_DIR`). Keep the directory private and the file readable only by its
owner. `.env.example` contains placeholders and the recommended feature flags:

```dotenv
CCBOT_CHAT_SCOPED_TOPICS=true
CCBOT_TOPIC_OWNER_LOCK=true
CCBOT_SHOW_USER_MESSAGES=false
CCBOT_SHOW_TOOL_CALLS=false
CCBOT_SHOW_THINKING=false
CCBOT_FIXED_WORKDIR=/srv/project
CCBOT_IGNORE_GENERAL_TOPIC=true
CCBOT_SESSION_RECOVERY=true
CCBOT_FILE_TRANSFER=true
# CCBOT_PERMISSION_CHOICE=true
```

Create the workspace first, with permissions for the account running CCBot.
`CCBOT_FIXED_WORKDIR` must resolve to an existing absolute directory; leave it
empty to retain the directory and session pickers. Restart CCBot after editing
its configuration. Every flag above defaults to `false` (or empty) when
omitted, for compatibility with existing installations. The one exception is
`CCBOT_NOTIFY_SINGLE_MENTION`, which is on unless set to `false`, `0`, `no`
or `off` (see
[Notification mentions](#notification-mentions)). With them all off the
bot behaves like the original laptop build: General-topic messages get the
usual "use a named topic" reply, a lost window unbinds its topic, documents get
the unsupported-content reply, and `ccbot files`/`send-file` refuse to run.

The hook installer preserves unrelated Claude settings and installs
`SessionStart`, `Stop`, and `Notification` hooks. Completion notifications mention
the recorded topic owner. The three display flags above suppress prompt echoes,
tool-call details, and thinking output. Progress notes are not thinking output
(see [Progress notes while Claude works](#progress-notes-while-claude-works)).

## Topics and ownership

- Routing uses `(chat_id, topic_id)`, so identical topic numbers in different
  groups do not collide. Authorization still checks the sender against
  `ALLOWED_USERS`.
- With owner locking enabled, a topic belongs to its allowed creator. If CCBot
  missed the creation event, the first allowed sender claims it. The first
  message receives an owner mention. Other users cannot control that topic
  through text, attachments, or buttons.
- Owners are recorded in `state.json` under
  `topic_owners["<chat_id>:<topic_id>"]`, including `user_id`, `username`,
  `first_name`, and `announced`. Authorization uses the stable numeric ID;
  usernames are refreshed when the owner sends another message. Ownership
  survives restarts and removal of a topic's window binding.
- With owner locking disabled, allowed users share the topic's single session.
- With `CCBOT_IGNORE_GENERAL_TOPIC=true`, General-topic updates are silently
  ignored, including commands, attachments, and callbacks. Use named topics
  for bot interaction.

With a fixed workspace configured, creating a topic immediately starts its own
tmux window and fresh Claude session in that directory. The first message or
supported attachment can also initialize a session if the creation event was
missed. Folder, existing-window, and resume pickers are skipped; stale picker
buttons cannot change the selection. Existing live bindings are preserved.

The workspace setting controls the starting directory and picker flow. It does
not restrict the operating-system account's filesystem access, and separate
topics can edit files in the same workspace.

## Permission mode choice

Requires `CCBOT_PERMISSION_CHOICE=true`. It lets the person starting a topic
session decide whether Claude asks before risky actions or runs every tool
without asking.

After picking a directory and then New or a saved session (or confirming a
directory with no saved sessions), the picker message changes to one more step:
**🛡 Normal**, **⚠️ Bypass**, or **Cancel**. The first message you sent is held
until you choose.

- **Normal** launches `CLAUDE_COMMAND` as before, so Claude follows your
  settings and asks before risky actions.
- **Bypass** adds `--dangerously-skip-permissions` (before `--resume` when
  resuming). Every tool, including shell commands, then runs without a prompt.

The confirmation message shows the chosen mode. The buttons carry a one-time
token: a second tap, a button from an old picker, or a tap from another topic
is rejected without starting anything. In a shared topic, only the person whose
message opened the setup can select, start, or bind a session in the window,
directory, session, and permission pickers; this applies even with owner
locking off (the owner lock itself is unchanged). Any allowed user can tap
Cancel, and a message from another allowed user in that topic discards the
unfinished setup and starts a new one for them. Picker state is kept in memory, so buttons left over
from before a bot restart are answered as expired. Cancel discards the held
message.

The mode is recorded per window in `state.json` as
`window_states.<window_id>.skip_permissions` (only written when `true`) and is
copied into recovery snapshots in `pending_recoveries`. `/recover` and startup
recovery relaunch with the same mode. Only the `/recover` reply mentions Bypass
mode; startup recovery restores it without a message. Binding an existing
window through the window picker always records it as Normal, because CCBot
cannot tell how that window was launched, so a later recovery of it starts in
Normal. A window that survived a bot crash and is re-adopted by recovery is
recorded with the current launch decision (the saved mode, or Normal when the
flag is off), not with whatever it was originally started with.
The fixed workspace never shows the picker and always starts in Normal.

With the flag off, the extra step never appears and Bypass is never added,
including during recovery. The flag is therefore a kill switch. A window that
recovery relaunches while the flag is off is recorded as Normal, so turning the
flag back on later does not bring Bypass back for that window. Windows that are
not relaunched keep their saved value. Older CCBot versions ignore the field,
so downgrading recovers every window in Normal mode.

Things to know before enabling it:

- Normal does not remove a permission flag that is already part of
  `CLAUDE_COMMAND` (`--dangerously-skip-permissions`,
  `--allow-dangerously-skip-permissions`, `--permission-mode`). CCBot logs a
  warning at startup in that case.
- Unless `skipDangerousModePermissionPrompt` is set in Claude's settings, Claude
  shows a one-time "No, exit / Yes, I accept" warning on its first Bypass
  launch. Text followed by Enter could select "No, exit", so CCBot does not
  type into that warning. After a Bypass launch, the held first message is only
  forwarded when the `SessionStart` hook confirmed startup and the pane shows no
  warning. Otherwise CCBot asks you to resend it (and to answer the warning
  with the controls shown in the topic, if it is visible). A later message sent
  while the warning is on screen is not forwarded either. This check, and the
  warning's controls in the topic, apply only to windows recorded as Bypass
  while the flag is on; detection requires the dialog's own title and option
  lines near the bottom of the pane, so Claude quoting the wording does not
  trigger it. A recovery that times out on this warning says so in its error.
- Claude refuses Bypass when it runs as root, and a managed
  `disableBypassPermissionsMode` setting overrides the flag. In both cases the
  session does not run in Bypass even though CCBot recorded it.
- `/mode` shows the live mode from Claude's footer, which can change during the
  session; the stored value is only the launch mode.
- Anyone allowed to type in a Bypass topic can run commands without a prompt.
  Enable `CCBOT_TOPIC_OWNER_LOCK` when several people share a group.

The detection of Claude's Bypass warning is based on its documented wording and
has not been checked against a live pane.

## Recovery after reboot

Requires `CCBOT_SESSION_RECOVERY=true`; `/recover` is registered only then.

At startup, CCBot uses the existing `state.json` to restore lost topic sessions
before stale-window cleanup. It runs `claude --resume <saved-session-id>` in each
conversation's original directory and reconnects its original Telegram topic
only after a matching `SessionStart` hook. A bot-only restart keeps surviving
windows. No user message or interrupted command is resent by recovery.

The same file stores pending recoveries, original session IDs, directories,
owners, display names, read offsets, and a tmux lifetime identifier. There is no
second recovery state file. A unique launch token prevents duplicate processes
after a bot crash, and the lifetime identifier prevents reused tmux IDs from
mixing topics after a server reset. The hook carries both identifiers in the
existing `session_map.json`; monitor offsets remain in `monitor_state.json`.

The original transcript, working directory, Claude login, and installed hook
must be available. A failed topic stays pending, with its saved state intact,
while other topics recover. Ordinary messages and attachments do not create a
replacement conversation or consume its unread output. The topic owner can
use `/recover` after fixing the cause. `/unbind` deliberately cancels recovery
and allows a new conversation; `/kill` also stops its recovery window. These
operations preserve the owner record and conversation files.

Previously closed or explicitly unbound topics are not resurrected from orphan
window records or transcript files. Recovery requires a saved topic binding or
pending recovery record; it never guesses the original topic from its name.

A topic that showed a background session is resumed as a normal session; see
[Background sessions](#background-sessions).

If tmux disappears while the bot keeps running, the dispatch and polling paths
preserve lost bindings before using new window IDs. Use `/recover` in each
affected topic, or restart the bot later to retry all pending topics.

An existing version 4 state is accepted without a separate migration file.
Legacy windows are retained only when their tmux lifetime, ID, name, directory,
and Claude process match. Invalid JSON stops startup instead of overwriting
saved sessions. Back up `state.json`, `session_map.json`, `monitor_state.json`,
and the original Claude transcripts before activation. Older CCBot versions
ignore pending recovery records, so a downgrade must restore the matching
pre-upgrade state backup while the bot is stopped.

## Telegram files and Claude instructions

Requires `CCBOT_FILE_TRANSFER=true`. Claude sessions moved to the background
with `/background` run outside tmux; the helpers find their topic through
`session_map.json` using `CLAUDE_CODE_SESSION_ID`.

Incoming Telegram documents are saved in a private topic inbox. Their local
paths and captions are forwarded to Claude. Files may be up to 20,000,000 bytes.
Existing photo and voice handlers remain available.

Outgoing files are sent explicitly from inside the topic's CCBot tmux pane:

```bash
ccbot files
ccbot send-file "/absolute/topic/outbox/report.csv" --caption "Requested report"
```

`ccbot files` returns the topic's inbox and outbox paths as JSON. The directories
live under `$CCBOT_DIR/files/<chat_id>/<topic_id>/`. Save the requested file
directly in that outbox; there is no automatic upload watcher. CSV, PDF, images,
spreadsheets, archives, and other regular files use the same helper, subject to
the 50,000,000-byte upload limit. Empty files, symlinks, hard links, and paths
outside the topic's outbox are rejected. The helper requires one unambiguous
named-topic binding and a recorded owner who is still allowed.

Successful delivery returns JSON containing `"sent": true` and the Telegram
message ID. An ambiguous network failure is not retried automatically; check the
topic before retrying to avoid duplicate uploads.

Copy [telegram-files-CLAUDE.md](telegram-files-CLAUDE.md) to
`~/.ccbot/CLAUDE.md`, then add this import to the existing
`~/.claude/CLAUDE.md` without replacing its other instructions:

```text
@~/.ccbot/CLAUDE.md
```

Use the actual configuration path when overriding `CCBOT_DIR`. Start a new
Claude session after changing its instructions. The example tells Claude to
create and send the requested deliverable, use the helper's resolved destination,
and report success only after confirmed delivery. The repository's root
`CLAUDE.md` contains developer instructions for CCBot itself; it is a separate
file from these runtime instructions.

## Delivery over a flaky connection

Slow answers and timeouts from `api.telegram.org` are treated as normal. After
a timeout, Telegram may or may not have applied the request, so the bot handles
three cases differently: never sent, refused, and possibly applied.

- Timeouts: 10s to connect and 30s for an answer, or 60s for Claude output.
  Slow and failed calls are logged at most once a minute, without message text
  or token.
- Typing into tmux, prompt detection and transcript reading do not wait for
  Telegram. Incoming updates are processed in order within a topic and in
  parallel between topics. Each topic has its own output queue, so a slow topic
  does not hold back another one.
- Claude output that was never sent is retried until the connection is back.
  When Telegram may already have it, it is sent at most twice more, so up to
  three copies can appear. Repeated HTTP 5xx answers end after about 8 minutes.
  If output is given up, the topic gets one notice that points to `/history`.
  The first message of a `!` command's output follows the same retry rules, but
  giving up is only logged.
- Plain text replaces MarkdownV2 only when Telegram refuses the formatted
  message or the conversion fails, never because of a timeout. The journal then
  shows `formatted message rejected`.
- A prompt with buttons follows earlier output, but overtakes it after 10
  seconds without a confirmation. It stays visible while newer output is being
  sent and then moves below it. If a question from Claude cannot be shown and
  is answered in the terminal, its text is sent once the connection is back.
- Status lines get one attempt, command replies three. If the first picker of a
  new topic cannot be delivered, the next message starts the setup again; the
  first message has to be sent again.
- Output still queued when the bot stops is read again from the transcript at
  the next start. After a crash, a few messages can appear twice.
- Deleted topics are looked for every 5 minutes instead of every minute.
- The `Stop` and `Notification` hooks hand the notification to a detached
  process and return to Claude Code at once. That process retries for about
  8 minutes and records every attempt in `$CCBOT_DIR/notify.log`.
- At startup the bot keeps retrying its first Telegram request instead of
  exiting, and a failure to register the command menu no longer stops it.

## Nested Claude sessions

An agent can start another Claude from a tool call, for example `claude -p` in
Bash. That child inherits the topic's tmux pane, and its hooks used to replace
the topic's session: `/history` showed nothing, replies stopped reaching
Telegram until the next `SessionStart` of the real session, and the topic got a
false "finished" notification.

The hook now walks up its process tree. If the Claude that fired it runs inside
another Claude session (both recorded in `~/.claude/sessions/<pid>.json`), the
hook ignores its `SessionStart`, `Stop` and `Notification` events. `/clear`,
resume, and background sessions are not affected. A Claude started in its own
tmux pane is not nested.

## First reply in a new session

A short first reply can be complete before the monitor's first look at the new
transcript. The monitor used to start at the end of the file, so that reply
never reached Telegram, although the finished notification did. It now starts at
the first entry written since the `session_map.json` check before the session
appeared. History from a resumed session is older than that and is not sent
again. A session that starts while the bot is down is still read only from the
time the bot starts.

## Progress notes while Claude works

Between tool calls, Claude Code shows short progress notes in the terminal,
marked `· summary`. The transcript stores them as `thinking` blocks in entries
with `thinkingDisplay: "updates"`, so `CCBOT_SHOW_THINKING=false` used to hide
them from Telegram. They are now sent as normal messages and listed in
`/history`, whatever that flag says. The flag still controls all other thinking,
including the empty blocks that Claude Code writes much more often.

## Background sessions

A topic can show a Claude Code background session (started with `claude --bg`,
`/background`, or the left arrow on an empty prompt). The job runs in Claude's
daemon, outside tmux; the topic window only shows it.

A session moved to the background with `/background` stays in its tmux pane:
Claude Code keeps the original interface there, parked on the background job
(`parkedJobId` in `~/.claude/sessions/<pid>.json`). The hook maps the job to
that pane, as it does for a pane running `claude attach <job>`, so a new
session ID after `/clear` stays bound to its topic. Replies, `Stop`
notifications and the working status line reach the topic like any other
session; the status parser accepts the prompt border with the session name
that background views draw.

CCBot records the job a window shows (`bg_job_id` in `state.json`, filled from
the live job whose session ID matches). Before it types a message, command,
photo, voice transcript or picker-queued text into such a window, it checks
what the window shows, because the viewer can leave the job:

- Back at a shell (Ctrl+Z, or Escape in agent view): CCBot types
  `claude attach <job>` into the shell, waits until the session is on screen,
  delivers the message and posts a short note saying it reattached.
- Claude's agent view, where Enter starts a new agent, or another session:
  the message is held. The reply has a Reattach button that restarts the pane
  (closing what it shows now) and runs `claude attach <job>`; resend after
  that. Agent view is recognized by its prompt placeholder and footer.
- The job is not running: the message is held with the same button.

Windows that run their own session are never checked. The other-session check
compares the pane title with the job's name, so it is skipped when
`CLAUDE_CODE_DISABLE_TERMINAL_TITLE` is set; the agent view and shell checks
still apply.

`/unbind` detaches the topic and leaves the job running. `/kill` closes only
the viewer window (and deletes the topic); the job keeps running in the
daemon, so stop it with `claude stop <job>` when it is no longer needed. After
a reboot, recovery resumes the conversation as a normal session in a new
window; remove the stale job row with `claude rm <job>`.

### Linking a running agent

A background session that no topic shows yet can be linked to a new topic:

```bash
ccbot link --dry-run <job-id | session-id | name> [--name "Topic name"]
systemctl --user stop ccbot
ccbot link <job-id | session-id | name> [--name "Topic name"]
systemctl --user start ccbot
```

`ccbot link` resolves the target with `claude agents --json` (job ID, session
ID, a hex prefix of 8+ characters, an exact or case-insensitive name, or a
unique part of a name). It refuses ambiguous targets and lists the candidates,
interactive sessions (run `/background` in them first), jobs without a
process, and sessions that a topic or a `ccbot` window already shows. It then
opens a window in tmux session `ccbot` running `claude attach <job>`,
registers it through the real `ccbot hook`, creates the forum topic with the
bot's token and binds it through CCBot's state code. On failure it removes
the window and session-map entry it created and deletes a topic it created
(reported as `orphan_topic` if that fails). It prints one JSON object.

Flags: `--name` sets the topic name (default: the session name, up to 128
characters; the window name is cut to 64). `--topic` binds an existing topic
instead of creating one; it must be known to CCBot and must not be bound to a
live window (a dead binding or pending recovery is replaced and reported).
`--chat-id` and `--user` pick the group and the routing user when CCBot's
state does not determine them. `--dry-run` prints the plan without changing
anything and works while the bot runs.

The bot must be stopped for a real link because it keeps `state.json` in
memory and would overwrite the new binding. The bot holds
`$CCBOT_DIR/bot.lock` while it runs and `ccbot link` refuses to start while
the lock is held. A bot older than this version holds no lock, so stop it
anyway.

The `ccbot-link` Claude Code skill wraps these steps (dry run, stop, backup,
link, start, verify). Install it as a copy:

```bash
install -D -m 644 docs/skills/ccbot-link/SKILL.md ~/.claude/skills/ccbot-link/SKILL.md
```

Then run `/ccbot-link <target>` in Claude Code. The skill is user-invoked
only.

## Answering Claude's prompts from Telegram

When Claude asks something, the topic shows the dialog text with arrow, Space,
Tab, Enter and Esc buttons. CCBot finds the dialog by reading the tmux pane, so
a Claude Code release that rewords its dialogs can break this: the
`Notification` hook still sends its mention, but no buttons appear. That
happened in December 2026, when Claude Code replaced the `☐` question header
with `Ask · Header` (or `Ask  Header   Header   Submit` for several questions)
and reworded the key hints, later also making them lowercase. A running session
keeps the version it was started with, so topics can differ.

The buttons now cover these dialogs, checked on 2.1.354, 2.1.355 and 2.1.358
(the last one for every dialog, the others for questions and Bash permission):
questions (single, multiple choice and several tabs), plan approval, permission
prompts, `/model`, `/config`, `/rewind`, and the "Trust this folder?" dialog.
The older wording is still recognized. A dialog counts only when its `esc to …`
hint line is at the bottom of the pane, so text that quotes a dialog does not
bring up buttons.

The same works in a topic that shows a background session through
`claude attach`. If the viewer has left the session (agent view or a shell), the
question is not in the pane and only the mention arrives; see
[Background sessions](#background-sessions) for reattaching.

To answer a question in your own words, send a normal message: Claude Code puts
it in "Type something else" and submits it. In a multiple-choice question the
text is only ticked as an extra choice; press Enter on Next or Submit to go on.

If buttons stop appearing after a Claude Code update, look for
`No interactive UI detected` in the bot log. It prints the last lines of the
pane. Capture the dialog into `tests/ccbot/panes/` and adjust `UI_PATTERNS` in
`terminal_parser.py`.

## Working and finished status

Each topic shows Claude's status line: `Working… (3s · ↓ 211 tokens)` while it
runs and `Worked for 3m 17s · done 23.03` when it finishes. It is one message
that is edited in place, and it is removed when the next message is sent to the
topic.

CCBot reads the line from the pane, above the input box. Claude Code may put
other lines in between (`✔ Update installed · /restart to apply`, a tip, the
task list) and an agent list below the box. Both used to hide the status, so the
finished line was often missing; they are now skipped.

While Claude works, the counters change every second. A change in the counters
alone is sent at most every 30 seconds, because all topics of a group share
Telegram's limit of 20 messages per minute and edits count too. A new activity
or the finished line is sent at once. After a bot restart, an idle topic gets
its last finished line once more.

## Notification mentions

Claude Code sometimes fires several `Stop` events in a row while it is still
working, and each one used to mention the topic owner again. Now only the
newest mentioned notification in a topic keeps its mention, so the owner gets
one ping per topic instead of a pile of them.

`Stop` and `Notification` share the same slot per topic. After a new
mentioned notification is sent, the hook deletes the previous one. If Telegram
refuses the delete, the hook edits the old message to plain text without the
mention. A previous message that is already gone counts as done. Every outcome
is written to `$CCBOT_DIR/notify.log`.

If both steps fail for a passing reason (HTTP 429, a 5xx error, or a network
timeout), the old message is kept in a short `pending` list for that topic and
retried with the next mentioned notification there. The list holds at most 5
messages; beyond that the oldest are dropped. A permanent refusal (another 4xx
error) is only logged, because retrying would not change the answer.
Cleanup is best-effort: if the hook's background process is killed after it
records the new mention but before cleanup finishes, the old mention stays.

Cleanup runs only after the new message is delivered, uses one short request
per step without retries, and never blocks or delays the new notification. If
an older notification finishes its retries after a newer one was sent, the
newer message keeps the mention and the late one is removed instead (Telegram
message IDs grow within a chat). Shared topics without an owner send no
mention, so they are not tracked and behave as before.

The last mentioned message per topic, with its pending list, is stored in
`$CCBOT_DIR/notify_last.json`. The file is safe to delete; entries older than
30 days expire automatically. If the file cannot be written, the new message
stays untracked and keeps its mention, and `notify.log` says so.

Set `CCBOT_NOTIFY_SINGLE_MENTION=false` (or `0`, `no`, `off`) to keep every
mention. The hook reads the flag from its own environment or `$CCBOT_DIR/.env`
on every event, so no restart is needed. In `.env` the last matching line wins
and an inline ` # comment` after an unquoted value is ignored, as with
python-dotenv. Deleting the bot's own messages needs no extra admin
rights.

## Existing installations

Changing `CCBOT_CHAT_SCOPED_TOPICS` changes the meaning of saved routing keys.
CCBot rejects a routing scope that differs from `state.json`; it does not guess
a migration. Stop the bot and back up its configuration and state first. Either
migrate bindings using their verified Telegram chat IDs, or archive the old
state and initialize fresh bindings. Preserve the original state to roll back.
Do not simply relabel the saved `routing_scope` field.

Old topics without owner records are claimed by the first allowed sender when
owner locking is enabled. If ownership must be preserved, populate verified
owner records while the bot is stopped before allowing new messages.

## Validation

Run the same checks as CI:

```bash
uv sync --all-extras
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/
uv run pyright src/ccbot/
uv run pytest --tb=short -q
```

Regression tests cover cross-group routing, General-topic dispatch, ownership
and callbacks, file boundaries and Telegram transport errors, hook installation,
fixed-workspace creation and retry behavior, and keeping only the newest
notification mention per topic (delete, edit fallback, late sends, concurrent
hooks, retrying transient cleanup failures, and the opt-out flag), and the
permission mode step (flag off unchanged, Normal and Bypass launches, stale and
foreign buttons, the held first message, persistence and recovery in the same
mode), and background sessions (job lookup that skips spare and dead
processes, the window view matrix, agent view detection from a sanitized pane,
auto-reattach from a shell, held input and the Reattach button, `bot.lock`,
and `ccbot link` resolution, planning, rollback and dry run). Recovery tests
cover cold
startup, bot crashes during launch, reused IDs, failed topics, and retained
owners and offsets. An integration test uses a unique tmux socket and a fake
Claude CLI that invokes the real hook, then destroys only that test server to
simulate a reboot; another checks that respawning a pane keeps its window ID.
Telegram transport is mocked; the suite does not send real
messages or attachments. Live Claude resume and an actual VM reboot have not
been exercised for this development update, and Claude's one-time Bypass
warning dialog has not been verified by hand.

Ruff's original `E4`, `E7`, `E9`, and `F` rule selection is explicit in
`pyproject.toml`, following the
[Ruff 0.16 migration guidance](https://astral.sh/blog/ruff-v0.16.0) after its
default rule set expanded. This keeps the project's previous lint scope stable
across tool upgrades.

## Development workflow for agents

Claude Code sessions working on this repository load a development workflow
adapted from [ECC](https://github.com/affaan-m/ECC) (MIT). Only the parts that
fit a Python Telegram bot were taken, rewritten for CCBot's constraints; ECC's
hook runtime was left out because it would run alongside `ccbot hook` in every
session. Nothing here changes bot behavior.

- `.claude/rules/dev-workflow.md`: read, plan, test first, verify, review, document.
- `.claude/skills/verify/`: runs the Validation commands above plus scans for
  committed tokens, stray `print()` calls, and handler code that bypasses the
  MarkdownV2 helpers, then prints a PASS/FAIL report.
- `.claude/agents/`: `python-reviewer` (correctness and CCBot conventions),
  `security-reviewer` (access control, file transfer, tmux input, secrets),
  `silent-failure-hunter` (swallowed errors and misleading fallbacks), and
  `tdd-guide` (test-first implementation using the project's pytest conventions).

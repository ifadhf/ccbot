---
name: ccbot-link
description: Link an already-running Claude Code background session (started with claude --bg, /background or the left arrow) to a new CCBot Telegram topic, so its replies and Stop notifications reach Telegram and messages in the topic reach the session. Use when the user asks to connect, link or bind a running agent or background session to CCBot or Telegram.
argument-hint: "<job-id | session-id | name> [--name \"Topic name\"]"
disable-model-invocation: true
---

# Link a running Claude session to CCBot

Target and options: $ARGUMENTS

This skill wraps `ccbot link` (CCBot 0.1.0+custom.8 or newer). `ccbot link` resolves
the target with `claude agents --json`, refuses ambiguous or already linked targets,
opens a window in tmux session `ccbot` running `claude attach <job>`, registers it
through the real `ccbot hook`, creates the topic with the bot's own token (never
printed), and writes the binding through CCBot's state code. It refuses to change
anything while the bot runs (the bot holds `bot.lock`), so this skill stops and
restarts the service around it.
Source of this file: /opt/ccbot/src/docs/skills/ccbot-link/SKILL.md.

## Rules

- Never read, print or source `/opt/ccbot/.env`. Never call the Telegram API yourself; `ccbot link` makes the only Telegram calls.
- Never edit `~/.ccbot/state.json`, `session_map.json` or `monitor_state.json` by hand.
- Never send keys to, kill or rename windows in tmux session `ccbot`. Never stop, remove or attach to agents yourself.
- Never hardcode chat or user IDs; `ccbot link` reads them from CCBot's state.
- If this skill stopped the service, start it again even when a step failed.
- Retry a failed link at most once, then report.
- Shell variables do not survive between Bash calls: note the values you need (was the service active, backup path, start time, IDs) from each command's output.

## 1. Check the tool

    export XDG_RUNTIME_DIR=/run/user/$(id -u); ccbot link --help >/dev/null 2>&1 && echo ok || echo missing

If it prints `missing`, stop and say CCBot must be 0.1.0+custom.8 or newer.

## 2. Resolve the target (read-only, bot keeps running)

Quote the target as one shell word; pass `--name` only if the user gave one.

    ccbot link --dry-run '<target>' [--name '<topic name>']

It prints one JSON object.
- `error` with `candidates`: show them as a table (id, kind, name, state, cwd) and ask the user to run `/ccbot-link <id>` with one of them. Stop.
- `error` saying the target is an interactive session: explain the options in "Interactive sessions" and stop.
- `error` with `chat_ids` (pass `--chat-id`) or `user_ids` (pass `--user`): show the listed values, ask which one, and repeat this step with that flag.
- `error` saying the session is already linked or already shown in a window: report it; the session already has a topic or a `ccbot` window. Stop.
- Any other `error`: report it verbatim and stop.
- Otherwise note `target.job_id`, `target.name`, `target.session_id`, `chat_id` and `topic`.

## 3. Stop the bot and back up state

    export XDG_RUNTIME_DIR=/run/user/$(id -u); systemctl --user is-active ccbot

Note whether it printed `active`. If so:

    export XDG_RUNTIME_DIR=/run/user/$(id -u); systemctl --user stop ccbot; systemctl --user is-active ccbot || true

It must no longer print `active`. Then back up (use the job id from step 2):

    B=~/.ccbot/backup-$(date +%F)-link-<job_id>; [ -e "$B" ] && B="$B-$(date +%H%M%S)"; mkdir -p "$B" && cp -p ~/.ccbot/state.json ~/.ccbot/session_map.json ~/.ccbot/monitor_state.json "$B"/ && echo "$B"

## 4. Link

    ccbot link '<target>' [the same flags as step 2]

Note `linked`, `window_id`, `window_name`, `session_map_key`, `thread_id`, `chat_id`, `session_id`, `job_id`. If it says `CCBot is running; stop it first`, the service is still up: go back to step 3. On failure (`rolled_back: true`) the command has removed the window and session-map entry it created; a topic it created but could not delete is reported as `orphan_topic` (tell the user to delete it in Telegram), and a window it could not close as `orphan_window`.

## 5. Start the bot again (always, if it was active in step 3)

    export XDG_RUNTIME_DIR=/run/user/$(id -u); date '+%F %T'; systemctl --user start ccbot; systemctl --user is-active ccbot

Note the printed time as START.

## 6. Verify (only after a successful link)

Wait about 10 seconds, then:

    export XDG_RUNTIME_DIR=/run/user/$(id -u); journalctl --user -u ccbot --since '<START>' --no-pager | grep -E ' - (ERROR|CRITICAL) - |Traceback' || echo "no errors"
    export XDG_RUNTIME_DIR=/run/user/$(id -u); journalctl --user -u ccbot --since '<START>' --no-pager | grep -F 'Started tracking session: <session_id>' || echo "not tracked yet"
    python3 -c 'import json,pathlib,sys; d=pathlib.Path.home()/".ccbot"; sm=json.loads((d/"session_map.json").read_text()); st=json.loads((d/"state.json").read_text()); print(sm.get(sys.argv[1],{}).get("session_id")); print(any(w==sys.argv[2] for b in st["thread_bindings"].values() for w in b.values()))' '<session_map_key>' '<window_id>'
    tmux display -p -t '<window_id>' '#{pane_current_command}|#{pane_title}'

Expected: no errors; the session is tracked (if not after 20 seconds, report it as a warning); the session-map entry has `<session_id>`; the binding prints True; the pane runs `claude`, and its title shows the session name or `claude attach <job_id>`. If anything is wrong, report it and offer to restore the backup (stop the service, copy the three files back from the backup folder, start it). Do this only with the user's go-ahead.

## 7. Report

A short table: topic name and thread id, window, job id and name, session id, backup folder, each verification result. Then tell the user:
- Messages in the topic go to the session. If the window falls back to a shell, CCBot reattaches by itself; if it shows agent view or another session, CCBot holds the message and offers a Reattach button.
- `/unbind` detaches the topic and leaves the session running. `/kill` closes the viewer window and deletes the topic; the background session keeps running (stop it with `claude stop <job_id>`).

## Interactive sessions

A `claude` session running in a normal terminal or VS Code cannot be linked where it runs: CCBot types into a tmux pane, and only background sessions can be opened in another terminal with `claude attach`. Options:
1. In that session, run `/background` (or press the left arrow on an empty prompt). It becomes a background session with a new id. Then run `/ccbot-link` with that id. The original terminal stays as a second viewer, which is fine.
2. Exit it and resume it from a new CCBot topic: send a message in the new topic, pick the directory, then pick the session.

A session already running in a `ccbot` tmux window needs no link: send a message in a new topic and pick that window.

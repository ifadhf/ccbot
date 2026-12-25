# Topic-Only Architecture

The bot operates exclusively in Telegram Forum (topics) mode. There is **no** `active_sessions` mapping, **no** `/list` command, **no** General topic routing, and **no** backward-compatibility logic for older non-topic modes. Every code path assumes named topics.

## 1 Topic = 1 Window = 1 Session

```
┌─────────────┐      ┌─────────────┐      ┌─────────────┐
│  Topic ID   │ ───▶ │ Window ID   │ ───▶ │ Session ID  │
│  (Telegram) │      │ (tmux @id)  │      │  (Claude)   │
└─────────────┘      └─────────────┘      └─────────────┘
     thread_bindings      session_map.json
     (state.json)         (written by hook)
```

Window IDs (e.g. `@0`, `@12`) are guaranteed unique within a tmux server session. Window names are stored separately as display names (`window_display_names` map).

## Mapping 1: Topic → Window ID (thread_bindings)

```python
# session.py: SessionManager
thread_bindings: dict[int, dict[int, str]]  # routing_id → {thread_id → window_id}
window_display_names: dict[str, str]  # window_id → window_name (for display)
```

- Storage: memory + `state.json`
- Written when: user creates a new session via the directory browser in a topic
- Purpose: route user messages to the correct tmux window

## Mapping 2: Window ID → Session (session_map.json)

```python
# session_map.json (key format: "tmux_session:window_id")
{
    "ccbot:@0": {
        "session_id": "uuid-xxx",
        "cwd": "/path/to/project",
        "window_name": "project",
    },
    "ccbot:@5": {
        "session_id": "uuid-yyy",
        "cwd": "/path/to/project",
        "window_name": "project-2",
    },
}
```

- Storage: `session_map.json`
- Written when: Claude Code's `SessionStart` hook fires, except for a Claude started inside another Claude session (e.g. `claude -p` from a tool call)
- Property: one window maps to one session; session_id changes after `/clear`
- Purpose: SessionMonitor uses this mapping to decide which sessions to watch

## Message Flows

**Outbound** (user → Claude):
```
User sends "hello" in topic (thread_id=42)
  → thread_bindings[user_id][42] → "@0"
  → send_to_window("@0", "hello")   # resolves via find_window_by_id
```

**Inbound** (Claude → user):
```
SessionMonitor reads new message (session_id = "uuid-xxx")
  → Iterate thread_bindings, find (user, thread) whose window_id maps to this session
  → Deliver message to user in the correct topic (thread_id)
```

**New topic flow**: First message in an unbound topic → directory browser → select directory → session picker (if existing sessions found) → permission mode picker (only with `CCBOT_PERMISSION_CHOICE=true`: Normal or Bypass, recorded as `WindowState.skip_permissions` and reused by recovery) → create window → bind topic → forward pending message (held back if Claude's one-time Bypass warning is showing).

**Resume session flow**: When selecting a directory with existing Claude sessions, a session picker UI is shown. Choosing a session runs `claude --resume <session_id>`. Note: messages continue writing to the original JSONL file, and current Claude Code reports the original session_id in the SessionStart hook (`source: "resume"`), so state stays consistent. As a safety net for hook timeout or older Claude Code versions that report a different session_id, the bot forces both window_state and session_map.json (via `override_session_map_entry`, under the hook's flock) to the resumed session_id.

**Topic lifecycle**: Closing/deleting a topic auto-kills the associated tmux window and unbinds the thread. Lost bindings are journaled for recovery instead of silently removed. A topic with pending recovery cannot create or select a replacement until its owner explicitly uses `/unbind`.

## Session Lifecycle

**Startup recovery**: `recovery.py` runs before stale-ID cleanup and monitoring. Existing `state.json` holds `pending_recoveries["routing_id:topic_id"]` and `tmux_session_identity`. Lost bindings are checkpointed before launching any new windows. Recovery uses the original directory and `claude --resume <session_id>` without resending a prompt. The window's recovery token and the hook's token, tmux lifetime, session ID, and directory must all match before rebinding. This path never forces a session-map entry. Failed records remain available for the owner's `/recover` command; unrelated topics continue.

**Background sessions**: A window can show a Claude background job (`claude attach <job>` or a TUI parked on it) instead of running the session. `WindowState.bg_job_id` records the job (filled lazily from the live job whose session ID matches, cleared when the window's session changes or recovery relaunches it). Before typing input, `handlers/bg_guard.py` checks the window: at a shell it reattaches and delivers; in agent view, on another session, or with the job stopped it holds the input and offers a Reattach button (`bg:ra:<window>`). The guard never writes `session_map.json`; only a reattach or `ccbot link` does. `/kill` closes only the viewer window; the job keeps running. `ccbot link` (bot stopped, `bot.lock`) binds a running job to a new topic.

**Cleanup**: Monitor offsets for pending conversations are preserved and unread output is not consumed while unbound. Live windows survive a bot-only restart. Input dispatch and background polling detect a changed tmux lifetime before trusting recycled window IDs. Hook entries from a different tmux lifetime cannot replace saved window state.

**Runtime change detection**: Each polling cycle checks for session_map changes:
- Window's session_id changed (e.g., after `/clear`) → clean up old session
- Window deleted → preserve its conversation and owner for recovery

# Message Handling

## Message Queue Architecture

One message queue + worker per topic, keyed by `(user_id, thread_id)`, for Claude output, status lines and prompts:
- Messages are sent in receive order (FIFO)
- Status messages always follow content messages; outdated ones are skipped
- A slow topic does not hold back another one

Incoming updates are processed in order within a topic and in parallel between topics (`TopicUpdateProcessor` in `routing.py`). Nothing between receiving a message and typing it into tmux may wait for Telegram; use `run_in_background` for confirmations.

**Message merging**: The worker automatically merges consecutive mergeable content messages on dequeue:
- Content messages for the same window can be merged (including text, thinking)
- tool_use breaks the merge chain and is sent separately (message ID recorded for later editing)
- tool_result breaks the merge chain and is edited into the tool_use message (preventing order confusion)
- Merging stops when combined length exceeds 3800 characters (to avoid pagination)

## Prompts with Buttons

- `enqueue_prompt` queues a prompt behind earlier output. After `PROMPT_MAX_WAIT` (10s) the status poller shows it anyway (`show_overdue_prompt`).
- A prompt that already has a message is edited at once, outside the queue.
- New output does not remove a prompt that is still on screen (`drop_outdated_prompt`). When the queue is empty, the prompt moves below the output.
- For a question announced in the transcript, the worker keeps the tool text until the prompt is shown or gone from the screen; in the second case it sends the text.

## Slow Connection

- `failure_kind` in `telegram_request.py` tells whether a failed call was never sent, answered with HTTP 5xx, or possibly applied. Only the last kind can create duplicates.
- Claude output uses `output_policy()`: retry without limit while it was never sent, at most `CONTENT_MAX_RESENDS` (2) resends when it may have arrived, then one notice per topic.
- Only a refused message falls back to plain text, never a timeout. "Message is not modified" counts as success.
- A `DeliveryReceipt` keeps the saved read offset back until output is delivered or given up, so output cut off by a stop is read again.

## Status Message Handling

**Conversion**: The status message is edited into the first content message, reducing message count:
- When a status message exists, the first content message updates it via edit
- If that edit keeps failing on the network, or an earlier status edit may still be applied, the status message is deleted and the content is sent as a new message
- Subsequent content messages are sent as new messages

**Polling**: Background task polls terminal status for all active windows at 1-second intervals. Send-layer rate limiting ensures flood control is not triggered.

**Deduplication**: The worker compares `last_text` when processing status updates; identical content skips the edit, reducing API calls.

## Rate Limiting

- `AIORateLimiter(max_retries=5)` on the Application (30/s global)
- On 429, AIORateLimiter pauses all concurrent requests (`_retry_after_event`) and retries after the ban
- On restart, the global bucket is pre-filled (`_level=max_rate`) to avoid burst against Telegram's persisted server-side counter
- Status polling interval: 1 second (skips enqueue when queue is non-empty)

## Performance Optimizations

**mtime cache**: The monitoring loop maintains an in-memory file mtime cache, skipping reads for unchanged files.

**Byte offset incremental reads**: Each tracked session records `last_byte_offset`, reading only new content. File truncation (offset > file_size) is detected and offset is auto-reset.

**New session start**: A session that is not tracked yet starts after the last entry older than the session_map check before it appeared (`find_start_offset`), not at end of file. A quick first reply can be complete before the first poll sees the transcript; resumed history stays unsent.

## Progress Notes

Claude Code stores the progress notes it shows in the terminal as `thinking` blocks in entries with `thinkingDisplay: "updates"`. `parse_entries` returns the non-empty ones as `text`, so `CCBOT_SHOW_THINKING=false` does not hide them.

## No Message Truncation

Historical messages (tool_use summaries, tool_result text, user/assistant messages) are always kept in full — no character-level truncation at the parsing layer. Long text is handled exclusively at the send layer: `split_message` splits by Telegram's 4096-character limit; real-time messages get `[1/N]` text suffixes, history pages get inline keyboard navigation.

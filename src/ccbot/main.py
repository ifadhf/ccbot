"""Application entry point — CLI dispatcher and bot bootstrap.

Handles these execution modes:
  1. `ccbot hook` — delegates to hook.hook_main() for Claude Code hook processing.
  2. `ccbot files` / `ccbot send-file` — file transfer helpers.
  3. `ccbot link` — bind a running background session to a topic (link.py).
  4. Default — takes bot.lock, initializes tmux session, and starts the
     Telegram bot polling loop via bot.create_bot().
"""

import logging
import sys

# Open descriptor holding <CCBOT_DIR>/bot.lock while the bot runs.
_bot_lock_fd: int | None = None


def main() -> None:
    """Main entry point."""
    if len(sys.argv) > 1:
        if sys.argv[1] in ("files", "send-file"):
            from .file_transfer import file_main

            file_main()
            return
        if sys.argv[1] == "hook":
            from .hook import hook_main

            hook_main()
            return
        if sys.argv[1] == "link":
            from .link import link_main

            link_main()
            return
        # Reject anything else: silently falling through to "start the bot"
        # means a typo (or `ccbot --help`) launches a second bot instance
        # that races the real one for Telegram updates.
        usage = "Usage: ccbot        start the Telegram bot\n       ccbot hook   run Claude Code hooks\n       ccbot files   show this topic's inbox/outbox\n       ccbot send-file PATH [--caption TEXT]   upload to this topic\n       ccbot link TARGET [--name NAME] [--topic ID] [--chat-id ID] [--user ID] [--dry-run]   bind a background session to a topic"
        if sys.argv[1] in ("-h", "--help"):
            print(usage)
            return
        print(f"Unknown argument: {sys.argv[1]}\n{usage}", file=sys.stderr)
        sys.exit(2)

    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=logging.WARNING,
    )

    # Import config before enabling DEBUG — avoid leaking debug logs on config errors
    try:
        from .config import config
    except ValueError as e:
        from .utils import ccbot_dir

        config_dir = ccbot_dir()
        env_path = config_dir / ".env"
        print(f"Error: {e}\n")
        print(f"Create {env_path} with the following content:\n")
        print("  TELEGRAM_BOT_TOKEN=your_bot_token_here")
        print("  ALLOWED_USERS=your_telegram_user_id")
        print()
        print("Get your bot token from @BotFather on Telegram.")
        print("Get your user ID from @userinfobot on Telegram.")
        sys.exit(1)

    logging.getLogger("ccbot").setLevel(logging.DEBUG)
    # AIORateLimiter (max_retries=5) handles retries itself; keep INFO for visibility
    logging.getLogger("telegram.ext.AIORateLimiter").setLevel(logging.INFO)
    logger = logging.getLogger(__name__)

    # Hold bot.lock for the bot's lifetime so `ccbot link` never writes
    # state.json while the bot runs (the bot would overwrite it).
    global _bot_lock_fd
    from .bot_lock import lock, try_lock

    lock_path = config.config_dir / "bot.lock"
    _bot_lock_fd = try_lock(lock_path)
    if _bot_lock_fd is None:
        logger.warning("waiting for bot.lock (is ccbot link running?)")
        _bot_lock_fd = lock(lock_path)

    from .tmux_manager import tmux_manager

    logger.info("Allowed users: %s", config.allowed_users)
    logger.info("Claude projects path: %s", config.claude_projects_path)

    # Ensure tmux session exists
    session = tmux_manager.get_or_create_session()
    logger.info("Tmux session '%s' ready", session.session_name)

    logger.info("Starting Telegram bot...")
    from .bot import create_bot

    application = create_bot()
    # bootstrap_retries=-1: keep retrying the startup getMe on network errors
    # instead of exiting on the first timeout and restart-looping under
    # systemd while the connection to Telegram is flaky.
    application.run_polling(
        allowed_updates=["message", "callback_query"], bootstrap_retries=-1
    )


if __name__ == "__main__":
    main()

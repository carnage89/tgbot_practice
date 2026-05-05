from __future__ import annotations

import logging

from app.bot import MeetingReminderBot


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def main() -> None:
    configure_logging()
    bot = MeetingReminderBot()
    bot.run()


if __name__ == "__main__":
    main()

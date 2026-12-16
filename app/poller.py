import logging
import threading
import time

from app.config import settings
from app.gmail import Gmail
from app.pipeline import AI_SERVICE_DOWN, handle_message

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("poller")

MAX_BACKOFF_SECONDS = 15 * 60

# One poll at a time per process: the loop below and the dashboard's "Check inbox now" share it.
# Two polls at once would also share one HTTP client to the AI service across two event loops.
POLL_LOCK = threading.Lock()


def poll_once() -> int:
    gmail = Gmail()
    message_ids = gmail.list_new_message_ids()
    for message_id in message_ids:
        try:
            handle_message(gmail, message_id)
        except AI_SERVICE_DOWN:
            # The rest of the batch would fail the same way. Stop, and let run_forever() wait.
            raise
        except Exception:
            # One bad email must not stop the loop.
            logger.exception("Failed to process %s", message_id)
    return len(message_ids)


def run_forever() -> None:
    """Poll the inbox until the process stops. Runs on its own, or in a thread of the web app."""
    logger.info("Polling every %s seconds", settings.poll_interval_seconds)
    delay = settings.poll_interval_seconds
    while True:
        try:
            with POLL_LOCK:
                count = poll_once()
            if count:
                logger.info("Handled %s new messages", count)
            delay = settings.poll_interval_seconds
        except AI_SERVICE_DOWN as error:
            # Double the wait each time, so an outage is not hammered with requests.
            delay = min(delay * 2, MAX_BACKOFF_SECONDS)
            logger.warning("AI service unavailable (%s). Next poll in %s seconds", error, delay)
        except Exception:
            logger.exception("Poll failed")
        time.sleep(delay)


def main() -> None:
    run_forever()


if __name__ == "__main__":
    main()

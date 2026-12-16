import logging
from email.utils import parseaddr

from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelRateLimitError,
    ModelServerError,
    ModelUnavailableError,
)

from app import db
from app.ai.decide import decide
from app.ai.schemas import Decision
from app.gmail import (
    ESCALATED_LABEL,
    PROCESSED_LABEL,
    Gmail,
    format_thread,
    get_body,
    get_headers,
    has_attachments,
)
from app.guards import skip_reason

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3

# The AI service is unreachable, overloaded or failing. Waiting fixes these, and every other
# email would fail the same way, so they are not the email's fault.
AI_SERVICE_DOWN = (ModelConnectionError, ModelRateLimitError, ModelUnavailableError, ModelServerError)


def handle_message(gmail: Gmail, message_id: str) -> None:
    event = db.start_event(message_id)
    if event is None:
        # Another attempt is handling it. Leave it unlabelled: if that attempt dies, the next
        # poll after STALE_CLAIM takes the message over.
        if db.is_in_flight(message_id):
            return
        gmail.add_label(message_id, PROCESSED_LABEL)
        return
    try:
        status, result = process(gmail, message_id, event)
        gmail.add_label(message_id, PROCESSED_LABEL)
        db.finish_event(event["id"], status, result)
        logger.info("%s %s %s", message_id, status, result)
    except AI_SERVICE_DOWN as error:
        # The message stays unlabelled, so the next poll picks it up again once the service is back.
        db.release_event(event["id"], str(error))
        raise
    except Exception as error:
        db.fail_event(event["id"], str(error))
        if event["attempts"] >= MAX_ATTEMPTS:
            # Never drop an email silently: hand it to a colleague.
            logger.error("Giving up on %s after %s attempts, escalating", message_id, event["attempts"])
            gmail.add_label(message_id, ESCALATED_LABEL)
            gmail.add_label(message_id, PROCESSED_LABEL)
        raise


def process(gmail: Gmail, message_id: str, event: dict) -> tuple[str, dict]:
    message = gmail.get_message(message_id)
    headers = get_headers(message)

    reason = skip_reason(message, headers, gmail.address)
    if reason:
        return "skipped", {"reason": reason}

    sender = parseaddr(headers.get("from", ""))[1]
    ticket_id = db.upsert_ticket(message["threadId"], sender, headers.get("subject", ""))
    db.save_message(ticket_id, message_id, "in", sender, get_body(message))

    # Sending cannot be undone, so a retry first asks Gmail whether a reply already went out.
    sent = gmail.find_reply(message) if event["attempts"] > 1 else None
    if sent and not event["result"]:
        # We save the decision before sending, so without one a colleague wrote this reply.
        return "skipped", {"reason": "already answered"}
    if sent:
        decision = Decision(**event["result"])
    else:
        thread = gmail.get_thread(message["threadId"])
        if gmail.is_escalated(thread):
            # A colleague owns this thread until they remove the needs-human label.
            return "skipped", {"reason": "thread is escalated"}
        decision = decide(format_thread(thread, gmail.address), has_attachments(message))
        db.save_decision(event["id"], decision.model_dump())
        sent = gmail.send_reply(message, decision.reply)

    db.save_message(ticket_id, sent["id"], "out", gmail.address, decision.reply)
    if decision.action == "escalate":
        gmail.add_label(message_id, ESCALATED_LABEL)
        db.update_ticket(ticket_id, "escalated", decision.section, decision.proposed_action)
    else:
        db.update_ticket(ticket_id, "answered", decision.section)
    return "processed", decision.model_dump()

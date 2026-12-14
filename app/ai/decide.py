import logging

from pydantic_ai import UnexpectedModelBehavior

from app.ai.agent import write_reply
from app.ai.classifier import classify
from app.ai.rules import CUSTOMER_STEPS, resolve_issue
from app.ai.schemas import Decision, Issue

logger = logging.getLogger(__name__)


def describe_action(step: str, issue: Issue) -> str:
    """The step plus the details a colleague needs to carry it out."""
    details = list(issue.part_numbers)
    if issue.order_number:
        details.append(f"order {issue.order_number}")
    if issue.days_since_delivery is not None:
        details.append(f"delivered {issue.days_since_delivery} days ago")
    return f"{step}: {', '.join(details)}" if details else step


def decide(thread: str, has_attachments: bool = False) -> Decision:
    """Run the AI steps for one email thread. The models propose, this function decides."""
    classification = classify(thread)

    def escalate(reason: str, proposed_action: str | None = None) -> Decision:
        return Decision(
            action="escalate",
            section=classification.section,
            reply=classification.acknowledgement,
            reason=reason,
            proposed_action=proposed_action,
        )

    if has_attachments:
        return escalate("The email has attachments")
    if classification.needs_human:
        return escalate(classification.reason)

    try:
        answer = write_reply(thread, classification.section)
    except UnexpectedModelBehavior:
        # Only invalid answers. Network and API errors still raise, so the pipeline retries them.
        logger.exception("The agent gave no valid reply, escalating")
        return escalate("The agent could not write a valid reply")

    # Work out the next step first, so a colleague sees it whatever the reason for escalating.
    step = resolve_issue(answer.issue) if answer.issue else None
    proposed_action = None
    if step and step not in CUSTOMER_STEPS | {"escalate"}:
        proposed_action = describe_action(step, answer.issue)

    if answer.action == "escalate":
        return escalate(answer.reasoning, proposed_action)
    if not answer.enough_information:
        return escalate("The knowledge base does not answer this", proposed_action)
    if step == "escalate":
        return escalate(f"A colleague handles this problem: {answer.issue.problem}")
    if proposed_action:
        return escalate(f"Next step: {step}", proposed_action)
    if answer.promises_an_action:
        return escalate("The reply promises an action")

    return Decision(
        action="reply",
        section=classification.section,
        reply=answer.reply,
        reason=answer.reasoning,
    )

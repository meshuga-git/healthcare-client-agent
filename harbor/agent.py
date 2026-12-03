"""Bounded model-assisted administrative orchestration; all execution remains code-owned."""

from __future__ import annotations
import inspect
import re
from .llm import ModelClient
from .policy import Privacy, safety_screen

PLANS = {
    "book": ["search_availability"],
    "reschedule": ["reschedule"],
    "cancel": ["cancel"],
    "confirm": ["confirm"],
    "faq": ["answer_faq"],
    "intake": ["send_intake_link"],
    "waitlist": ["join_waitlist"],
}
WRITES = {"hold_slot", "book", "reschedule", "cancel", "confirm", "join_waitlist", "send_intake_link"}


# A model decision and caller boolean are not sufficient to authorize writes.
# Generous language goes through a staffed/structured path rather than guessing.
_APPOINTMENT = r"(?: (?:my |the |this |an |a )?appointment)?"
_SLOT = r"(?: (?:my |the |this |an |a )?(?:appointment|slot|visit))?"
COMMAND_FORMS = {
    "cancel": rf"(?:cancel{_APPOINTMENT})",
    "confirm": rf"(?:confirm{_APPOINTMENT})",
    "reschedule": rf"(?:reschedule{_APPOINTMENT})",
    "hold_slot": rf"(?:(?:hold|book){_SLOT})",
    "book": rf"(?:book{_SLOT})",
    "join_waitlist": r"(?:join (?:the )?(?:waiting list|waitlist))",
    "send_intake_link": r"(?:send (?:me )?(?:(?:the|my|an) )?intake (?:link|form))",
}


def explicit_write_request(text: str, action: str) -> bool:
    """Accept only a narrow affirming command for the specific proposed write."""
    normalized = " ".join(text.casefold().split())
    intent = COMMAND_FORMS[action]
    return (
        re.fullmatch(r"(?:(?:can|could|would) you )?(?:please )?" + intent + r"(?: please)?[.!?]?", normalized)
        is not None
    )


class AgentOrchestrator:
    def __init__(self, client: ModelClient):
        self.client = client

    async def run(
        self,
        utterance: str,
        safe_context: dict,
        tool_handlers: dict,
        conversation_id: str,
        *,
        known_personal_values: tuple[str, ...] = (),
        verified: bool = False,
        user_confirmed: bool = False,
        requested_action: str | None = None,
    ) -> dict:
        """Handlers are zero-argument closures bound by API to validated requests.

        Model supplies no tool arguments and cannot expand available tools. Explicit
        patient confirmation plus a verified session is required for every write.
        Result payloads are returned to the caller, never sent back to a model.
        """
        safety = safety_screen(utterance)
        if safety:
            return {"status": "handoff", "rule": safety.rule, "message": safety.message, "results": []}
        context = {
            k: v
            for k, v in safe_context.items()
            if k in {"service_key", "slot_ids", "missing_fields", "available_count"}
        }
        sanitized = Privacy.redact(utterance, known_personal_values)
        results = []
        try:
            classification = await self.client.call("intent", dict(context, utterance=sanitized), conversation_id)
            intent = classification["intent"]
            if classification["handoff"] or intent == "other":
                return self._handoff(results)
            plan = PLANS.get(intent, [])
            if requested_action:
                # Explicit action is supplied only by the trusted API, never inferred by model.
                if requested_action not in set(PLANS.get(intent, [])) | (
                    {"hold_slot", "book"} if intent == "book" else set()
                ):
                    return self._handoff(results)
                plan = [requested_action]
            for action in plan:
                if len(results) >= 7:
                    return self._handoff(results)
                if action not in tool_handlers:
                    return self._handoff(results)
                if action in WRITES:
                    if not explicit_write_request(utterance, action):
                        return self._handoff(results)
                    if not (verified and user_confirmed):
                        return {
                            "status": "confirmation_required",
                            "intent": intent,
                            "message": "Verify your identity and explicitly confirm this action before proceeding.",
                            "results": results,
                        }
                if action == "search_availability" and context.get("missing_fields"):
                    return {
                        "status": "details_required",
                        "intent": intent,
                        "message": "Select a service and enter a start and end for your search. Nothing is booked.",
                        "missing_fields": context["missing_fields"],
                        "results": [],
                    }
                decision = await self.client.call(
                    "dialog",
                    dict(context, intent=intent, verified=verified, allowed_actions=[action, "handoff"]),
                    conversation_id,
                )
                if decision.get("handoff") or decision.get("next_action") != action:
                    return self._handoff(results)
                value = tool_handlers[action]()
                if inspect.isawaitable(value):
                    value = await value
                results.append({"tool": action, "result": value})
                if action in WRITES:
                    # The committed tool result is the receipt. An optional model
                    # follow-up must never change a success into a false handoff.
                    return self.completed_write(intent, action, value)
            # Read-only workflow may still request a concluding planner step.
            decision = await self.client.call(
                "dialog",
                {"intent": intent, "verified": verified, "allowed_actions": ["finish", "handoff"]},
                conversation_id,
            )
            if decision.get("handoff") or decision.get("next_action") != "finish":
                return self._handoff(results)
            return {
                "status": "completed",
                "intent": intent,
                "message": "The administrative request has been processed. Review the returned details.",
                "results": results,
            }
        except Exception:
            # No exception text/raw intake/factors leaks to patient or model.
            return self._handoff(results)

    @staticmethod
    def completed_write(intent, action, value):
        """Return the same deterministic receipt for original or replayed writes."""
        return {
            "status": "completed",
            "intent": intent,
            "message": "Receipt for the original confirmed action. Check your appointment for its current status.",
            "results": [{"tool": action, "result": value}],
        }

    @staticmethod
    def _handoff(results):
        return {
            "status": "handoff",
            "message": "Staff assistance is required. No further automated action will be taken.",
            "results": results,
        }

"""The cards the self-config tools draw (pure data and words): a change of the
agent's own outside people, tool limits, libraries or department is made only
by a person's press on a card in the chat. The routes that make the change
take no session token, so the tool proposes and the person applies."""

import os

SESSION_ID = os.environ.get("OTO_SESSION_ID", "")
CARDS_PATH = "/v1/cards"

#: What the agent reads once its card is drawn.
CARD_DRAWN = "A card is in the chat in the dashboard. Nothing changes until someone presses it."
#: The draw's refusal with nobody at the keyboard (``services/cards/status.NO_PERSON``).
NO_PERSON = "A card shows only in a chat with a person in it."
NOBODY_THERE = "Ask a manager to change this in the agent's settings."


def card_body(action: str, params: dict, note: str = "") -> dict:
    """The draw's body: one ``do`` button running ``action`` on ``params``."""
    return {"session_id": SESSION_ID, "note": (note or "").strip()[:1000],
            "buttons": [{"id": "do", "kind": "do", "action": action, "params": params}]}


def refusal_words(detail: str) -> str:
    """The route's refusal as the agent tells the person."""
    return f"{detail} {NOBODY_THERE}" if detail.strip() == NO_PERSON else detail

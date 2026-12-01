"""Commands handled by code BEFORE the engine (architecture Phase 2/3 section 6), and fixed texts.

Only a message that is (nearly) just the command counts, so "stop the order" or "I want to start a
routine" still go to the engine. English and light Nigerian Pidgin variants.
"""

from __future__ import annotations

import re
from typing import Literal

Command = Literal["stop", "start", "human"]

_FILLER = r"(?:please|pls|plz|abeg|biko|now|o|oh|jare|ok|okay|thanks|thank you)"


def _cmd(*alts: str) -> re.Pattern[str]:
    core = "|".join(alts)
    return re.compile(rf"^(?:{_FILLER}\s+)*(?:{core})(?:\s+{_FILLER})*$", re.IGNORECASE)


_STOP = _cmd(
    r"stop", r"stop all", r"unsubscribe", r"opt ?out", r"stop (?:the |all |your )?(?:reminders?|messages?|"
    r"msgs?|texts?|follow ?ups?|promos?|marketing)", r"no more (?:reminders?|messages?)",
    r"cancel (?:the |all )?(?:reminders?|messages?)",
    # Pidgin
    r"stop am", r"make (?:una|you) stop(?: (?:am|dey send(?: me)?(?: message| messages)?))?",
    r"(?:i )?no (?:wan|want) (?:any )?(?:message|messages|reminder|reminders)(?: again)?",
    r"(?:una |you )?(?:no|don'?t) send me (?:message|messages|reminder|reminders)? ?again",
    r"comot me(?: for (?:the |una )?list)?", r"(?:abeg )?remove me(?: from (?:the |your |una )?list)?",
)
_START = _cmd(
    r"start", r"unstop", r"subscribe", r"resubscribe", r"opt ?in", r"resume",
    r"start (?:the )?(?:reminders?|messages?)(?: again)?", r"start again",
    r"turn (?:on )?reminders? (?:back )?on", r"reminders? on",
    # Pidgin
    r"(?:una |you )?(?:fit )?(?:dey|start) send(?: me)? (?:message|messages|reminder|reminders)? ?again",
    r"add me back", r"i don (?:come )?back",
)
_HUMAN = _cmd(
    r"human", r"agent", r"person", r"a person", r"a human", r"real person", r"live agent",
    r"human agent", r"customer care", r"customer service", r"support",
    r"(?:talk|speak|chat) (?:to|with) (?:a |an |some ?one|somebody|the )?(?:human|person|agent|team|staff)",
    # Pidgin
    r"(?:i )?(?:wan|want) (?:talk|yarn|speak) (?:to|with) (?:person|human|una person|somebody)",
    r"(?:give me|find me|connect me to) (?:person|human|somebody)", r"make person talk to me",
)


def normalise(text: str) -> str:
    t = re.sub(r"[^\w\s']", " ", (text or "").lower())
    return " ".join(t.split())


def detect(text: str) -> Command | None:
    t = normalise(text)
    if not t or len(t) > 60:
        return None
    if _STOP.fullmatch(t):
        return "stop"
    if _START.fullmatch(t):
        return "start"
    if _HUMAN.fullmatch(t):
        return "human"
    return None


STOP_REPLY = ("Done, you're unsubscribed: we won't send you reminders or follow-ups. You can still "
              "message us any time, and reply START if you'd like reminders again.")
START_REPLY = ("Welcome back! Reminders are on again. Reply STOP any time to turn them off.")
NON_TEXT_REPLY = ("Thanks for sending that! I can only read text messages for now. Please type your "
                  "question, or reply HUMAN to talk to a person on the team.")
LOCATION_REPLY = ("Thanks! I can't read map pins yet. Please type your delivery address and city, "
                  "and I'll add them.")
UNAVAILABLE_REPLY = ("Sorry, I'm having a short break and couldn't answer that. Please try again in a "
                     "little while, or reply HUMAN to talk to a person on the team.")
CAP_REPLY = ("Sorry, I can't answer more questions right now. Reply HUMAN and a person on the team "
             "will help you.")


def human_reply(contact_label: str, mode: str) -> str:
    from ..safety import handover_note  # noqa: PLC0415

    base = f"Of course, I've passed this chat to {contact_label} with a short summary."
    return f"{base} {handover_note('test' if mode == 'test' else 'live')}"


__all__ = ["CAP_REPLY", "LOCATION_REPLY", "NON_TEXT_REPLY", "START_REPLY", "STOP_REPLY",
           "UNAVAILABLE_REPLY", "Command", "detect", "human_reply", "normalise"]

"""Fast, conservative conversational routing plus validated AI intent shapes."""
from __future__ import annotations
import re
from typing import Literal
from pydantic import BaseModel, Field, ConfigDict


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["agenda","availability","lookup","reminders","tasks","calendars","now","help","chat","propose","unknown"]
    confidence: Literal["high","low"]
    query: str | None = Field(default=None,max_length=1200)


def normalize(text):
    text=text.strip().lower().replace("’","'").replace("‘","'")
    text=re.sub(r"^(?:(?:hey|hi|hello)[,! ]+|(?:please|can you|could you|would you)\s+)+","",text)
    return re.sub(r"\s+"," ",text).strip(" ?!.")


def social(text):
    s=re.sub(r"\s+"," ",text.strip().lower().replace("’","'")).strip(" ?!.")
    if re.fullmatch(r"(?:hi+|hey+|hello+|yo|hiya|good (?:morning|afternoon|evening|night))(?:\s+(?:bot|there|scheduler|junior))?",s):
        return "Hi! 👋 Ask me about your plans, free time, or tell me what to schedule."
    if re.fullmatch(r"(?:thanks?(?: (?:you|a lot|so much))?|thank you|cheers|nice|great|ok(?:ay)?|got it|cool|lol|haha|👍|🙏)",s):
        return "You're welcome! Let me know if you need anything else."
    if re.fullmatch(r"(?:how (?:are|r) you(?: doing)?|what'?s up|how'?s it going|test|ping)",s):
        return "I'm here! Ask me what's on tomorrow, or tell me an event or reminder to add."
    return None


def availability(text):
    s=normalize(text)
    return bool(re.search(r"\b(?:when (?:am i|i'?m|are we) (?:free|available)|(?:find|show|check) (?:me )?(?:some |my )?free (?:time|slots?)|free timing|free slots?|availability)\b",s)
        or re.match(r"^(?:am i|will i be|are we|would i be) (?:free|available)\b",s)
        or re.match(r"^(?:do i have|have i got|is there) (?:any |some |a )?(?:free time|free slots?|time free)\b",s)
        or re.match(r"^(?:what|which) (?:time|times|slots?) (?:am i|are we|are) (?:free|available)\b",s))


def agenda(text):
    s=normalize(text)
    if re.match(r"^(?:add|create|put|delete|remove|cancel|change|edit|move|reschedule|update|remind|set)\b",s):
        return False
    return bool(re.match(r"^(?:list|show|upcoming|plans?|agenda)\b",s)
        or re.fullmatch(r"schedule(?:\s+(?:(?:for|on)\s+)?(?:today|tonight|tomorrow|tmr|tmrw|yesterday|this week|next week|this weekend|next weekend|(?:next |this )?(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)|\d{1,2} [a-z]{3,9}(?: \d{4})?|\d{1,4}[-/]\d{1,2}(?:[-/]\d{1,4})?))?",s)
        or re.match(r"^what(?:'?s| are| is)\s+(?:on\b|(?:my|the)\s+(?:plans?|schedule|events?|agenda|appointments?)\b)",s)
        or re.match(r"^what(?: have i got| do i have| am i doing| is happening|'?s happening| will i be doing)\b",s)
        or re.match(r"^(?:do i have|have i got|is there)\s+(?:anything|any (?:plans?|events?|appointments?)|something)\b",s)
        or re.match(r"^(?:am i|will i be)\s+(?:busy|booked)\b",s)
        or re.match(r"^how(?:'?s| is)\s+my\s+(?:day|week|schedule|calendar)\b",s)
        or re.match(r"^anything (?:on|planned|scheduled)\b",s))


def alias(text):
    s=normalize(text)
    if re.fullmatch(r"(?:what(?:'?s| is) the time(?: now)?|what time is it(?: now)?|what(?:'?s| is) (?:the|today'?s) date|current time|time now)",s):
        return "/now"
    if re.fullmatch(r"(?:help(?: me)?|what can you do|how (?:do i use (?:this|the bot|you)|does (?:this|the bot|it) work)|show (?:the )?menu)",s):
        return "/menu" if "menu" in s else "/help"
    if re.fullmatch(r"(?:show|list|check|what(?:'?s| are))\s+(?:me\s+)?(?:all\s+)?(?:my\s+)?(?:tasks|to-?dos|task list)",s):
        return "/tasks"
    if re.fullmatch(r"(?:show|list|check|what(?:'?s| are))\s+(?:me\s+)?(?:all\s+)?(?:my\s+)?(?:upcoming\s+)?reminders",s):
        return "/reminders"
    return None


def lookup(text):
    s=normalize(text)
    m=re.fullmatch(r"(?:when (?:is|are)|what time (?:is|are)|where (?:is|are))\s+(?:my\s+)?(.+)",s)
    if m and not re.match(r"^(?:it|the time|i|we|my free|the date)\b",m[1]):
        return m[1]
    return None


def question(text):
    s=normalize(text)
    return text.strip().endswith("?") or bool(re.match(r"^(?:what|why|how|where|when|who|is|are|do|does|did|can|could|would|should|will)\b",text.strip(),re.I)) or bool(re.match(r"^(?:what|why|how|where|when|who|is|are|do|does|did|can|could|would|should|will)\b",s))


def bare_day(text):
    return bool(re.fullmatch(r"(?:today|tomorrow|tmr|tmrw|tonight|yesterday|(?:next |this )?(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)|\d{1,2} [a-z]{3,9}(?: \d{4})?|\d{1,4}[-/]\d{1,2}(?:[-/]\d{1,4})?)",normalize(text)))


def schedule_verb(text):
    s=normalize(text)
    return bool(re.match(r"^schedule\s+\S",s) and not agenda(text))


def clear_event_phrase(text):
    s=normalize(text)
    # Established simple noun phrases or explicit time/date statements retain
    # the event parser; chatty statements and questions do not.
    return (not question(text) and not re.match(r"^(?:i (?:am|feel|think|don't|do not|like|want|need|can|can't)|i'm|we (?:are|need)|it is|it's|this is|that is)\b",s))


def allowed_proposal(text):
    return bool(text and len(text)<=1200 and "\n" not in text and
                re.match(r"^(?:add|create|put|move|change|edit|reschedule|update|delete|remove|cancel|remind me|set a reminder)\s+\S",text,re.I))

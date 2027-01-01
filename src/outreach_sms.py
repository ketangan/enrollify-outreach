"""Shared deterministic wording for manual text and email outreach."""

from __future__ import annotations

import re

from src import config, outreach_location


TONE_CASUAL = "casual"
TONE_DIRECT = "direct"
TONE_WARM = "warm"
TONES = (TONE_CASUAL, TONE_DIRECT, TONE_WARM)
DEFAULT_TONE = TONE_WARM

OPTION_WEBSITE_EXAMPLES = "website_examples"
OPTION_SBMC = "sbmc"
OPTION_FLEXIBLE_SCOPE = "flexible_scope"
OPTION_ENROLLMENT = "enrollment"
OPTION_BOOKING = "booking"
OPTION_ENROLLMENT_AND_BOOKING = "enrollment_and_booking"

OPTION_WIX_FREE = "wix_free"
OPTION_WIX_PAID = "wix_paid"
WIX_OPTIONS = {OPTION_WIX_FREE, OPTION_WIX_PAID}

OPTION_ORDER = (
    OPTION_SBMC,
    OPTION_WEBSITE_EXAMPLES,
    OPTION_FLEXIBLE_SCOPE,
    OPTION_ENROLLMENT,
    OPTION_BOOKING,
    OPTION_ENROLLMENT_AND_BOOKING,
    OPTION_WIX_FREE,
    OPTION_WIX_PAID,
)

OPTION_LABELS = {
    OPTION_WIX_FREE: "Wix — Free website",
    OPTION_WIX_PAID: "Wix — Paid website",
    OPTION_SBMC: "South Bay Music Conservatory website",
    OPTION_WEBSITE_EXAMPLES: "Website examples / prior experience",
    OPTION_FLEXIBLE_SCOPE: "Flexible scope / budget",
    OPTION_ENROLLMENT: "Enrollment capabilities",
    OPTION_BOOKING: "Booking / scheduling capabilities",
    OPTION_ENROLLMENT_AND_BOOKING: "Combined enrollment + booking",
}

STATUS_NATURAL = "Natural"
STATUS_GETTING_LONG = "Getting long"
STATUS_TOO_SALESY = "Too salesy"

# Thresholds in characters, per the page spec: under ~450 is natural,
# 450-550 is getting long, above 550 is too salesy.
_LENGTH_GETTING_LONG = 450
_LENGTH_TOO_SALESY = 550

def display_business_type(value: str) -> str:
    label = " ".join(str(value or "").strip().replace("_", " ").split())
    labels = {
        "music": "music schools", "music school": "music schools", "martial arts": "martial arts schools",
        "coding stem": "coding and STEM programs", "preschool": "preschools",
        "dance": "dance studios", "art": "art schools", "language": "language schools",
        "sports": "sports programs", "daycare": "daycare centers", "montessori": "Montessori schools",
        "gymnastics": "gymnastics programs", "swim": "swim schools", "tutoring": "tutoring centers",
        "other": "",
    }
    return labels.get(label.casefold(), label)


def selected_options(raw_options) -> list[str]:
    """Keep every selected point in display order, merging overlapping choices."""
    wanted = {o for o in (raw_options or []) if o in OPTION_ORDER}
    if WIX_OPTIONS <= wanted:
        raise ValueError("Choose either the free or paid Wix option.")
    if {OPTION_ENROLLMENT, OPTION_BOOKING} <= wanted:
        wanted.add(OPTION_ENROLLMENT_AND_BOOKING)
    if OPTION_ENROLLMENT_AND_BOOKING in wanted:
        wanted.difference_update({OPTION_ENROLLMENT, OPTION_BOOKING})
    return [o for o in OPTION_ORDER if o in wanted]


def message_status(message: str) -> str:
    """Natural / Getting long / Too salesy, purely by character count —
    no AI, matches the page's own stated thresholds."""
    length = len(message or "")
    if length > _LENGTH_TOO_SALESY:
        return STATUS_TOO_SALESY
    if length > _LENGTH_GETTING_LONG:
        return STATUS_GETTING_LONG
    return STATUS_NATURAL


SMS_LIMIT = 3
REASONS = {
    "no_website": "No website", "outdated": "Outdated website",
    "broken": "Website unavailable / broken", "reviews": "Positive customer reviews",
    "enrollment": "Enrollment process", "booking": "Booking / scheduling process",
    "general": "General website improvement", "custom": "Custom",
}
INTRO = {
    "warm": "Hi {name}! I'm Ketan, and I run a business called Pontora.",
    "casual": "Hi {name}! I'm Ketan from Pontora.",
    "direct": "Hi {name}, I'm Ketan, one of the co-founders of Pontora.",
}


def _sentence(text):
    text = (text or "").strip()
    return text + "." if text and text[-1] not in ".!?”…" else text


def _observation(name, text):
    text = _sentence(text)
    fragment = re.match(r"^(noticed|saw|came across|found|really liked|liked|loved|was|looked at|read)\b", text, re.I)
    if fragment:
        text = "I " + text[0].lower() + text[1:]
    if not name or re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.I):
        return text
    if not text:
        return f"I came across {name} and wanted to reach out."
    if fragment and text.startswith(("I noticed ", "I saw ")):
        return f"I came across {name} and {text[2:]}"
    if text.startswith(("I noticed ", "I saw ", "I liked ", "I really liked ", "I loved ")):
        return f"When I came across {name}, {text}"
    if text.startswith("I came across"):
        return f"I'm reaching out about {name}. {text}"
    return f"I came across {name}. {text}"


def _terms(category):
    label = display_business_type(category).lower()
    # Audience, activity, signup term, comparable businesses.
    groups = [
        (("teacher", "instructor"), ("students", "lessons", "lesson sign-ups", "independent teachers")),
        (("preschool", "daycare", "montessori", "child care"), ("families", "tours", "enrollment", "local schools")),
        (("music",), ("students", "lessons", "enrollment", "music schools")),
        (("dance", "gymnastics", "martial arts", "swim", "sports", "art school"),
         ("students", "classes", "registration", "studios and schools")),
        (("tutor", "language", "coding", "stem"), ("students", "sessions", "registration", "education programs")),
        (("workshop",), ("participants", "workshops", "reservations", "local businesses")),
    ]
    for keywords, terms in groups:
        if any(word in label for word in keywords):
            return terms
    return "customers", "appointments", "sign-ups", "local businesses"


def _wix_pitch(free, email, context):
    price = config.WIX_ANNUAL_RANGE
    mentioned = re.search(r"\bwix(?:site)?\b", context, re.I)
    priced = mentioned and re.search(r"\$\s*\d|\d+\s*(?:dollars|USD)", context, re.I)
    if free:
        if email:
            intro = "" if mentioned else "I noticed you're currently using Wix's free website setup. "
            plan = "a paid Wix plan" if priced else f"a {price} annual Wix subscription"
            return (f"{intro}We could help you create a modern, professionally designed website "
                    f"with your own domain and no Wix advertisements, without having to take on {plan}.")
        cost = "" if priced else f", which can cost {price} a year"
        return ("I'd love to help you create a fresh, modern website with your own domain and no Wix "
                f"advertisements, without having to upgrade to a paid Wix plan{cost}.")
    if email:
        lead = "" if priced else f"With Wix's basic website and booking plans costing around {price} annually, "
        return (f"{lead}I thought it might be worth exploring an alternative. We build custom websites "
                "that offer greater design flexibility and can potentially reduce your recurring website expenses.")
    lead = "" if priced else f"With Wix's basic website and booking plans costing around {price} a year, "
    return f"{lead}I'd be happy to explore a more flexible website setup that could lower your ongoing costs."


def compose_message(*, business_name, observation="", contact_name="", business_type="",
                    tone=DEFAULT_TONE, options=None, reason="general", custom_transition="", email=False, zip_code=""):
    chosen = selected_options(options)
    audience, activity, signup, peers = _terms(business_type)
    both = OPTION_ENROLLMENT_AND_BOOKING in chosen
    enroll = both or OPTION_ENROLLMENT in chosen
    book = both or OPTION_BOOKING in chosen
    examples = OPTION_WEBSITE_EXAMPLES in chosen
    sbmc = OPTION_SBMC in chosen
    name = (business_name or "").strip()
    intro = INTRO.get(tone, INTRO[DEFAULT_TONE]).format(name=(contact_name or "").strip() or "there")
    tier = outreach_location.tier(zip_code)
    if tier.value:
        intro = intro.removesuffix(".") + ", " + tier.value + "."
    if not tier.visit:
        peers = peers.removeprefix("local ")
    observed = _observation(name, observation)
    transitions = {
        "no_website": f"I thought it might be worth putting together a website that gives prospective {audience} a better idea of what you offer.",
        "outdated": "I'd love to help give your website a fresh look that better reflects your business today.",
        "broken": "I'd be happy to help you get a fresh, modern website up and running again.",
        "reviews": "I think a well-designed website could complement the reputation you've built.",
        "enrollment": f"I thought there might be a way to make {signup} easier for both you and your {audience}.",
        "booking": f"I think we could make it easier for {audience} to book directly through your website.",
        "general": f"I'd love to help you create a website that shows {audience} what you offer and makes it easy to get in touch.",
        "custom": _sentence(custom_transition),
    }
    transition = transitions.get(reason, transitions["general"])
    if reason == "no_website" and "teacher" in display_business_type(business_type).lower():
        transition = "A website could give new students a feel for your lessons and make it easier to find you."
    if reason == "general" and (book or enroll):
        transition = f"I'd love to help you put together a website that gives {audience} a clearer picture of what you offer."
    if reason == "custom" and not transition and not chosen:
        transition = transitions["general"]
    if transition and transition.rstrip(".!?").casefold() in observed.casefold():
        transition = ""
    if WIX_OPTIONS.intersection(chosen):
        # Retain a separate process goal or the writer's own transition.
        extra = transition if reason in ("booking", "enrollment") else ""
        if reason == "custom" and custom_transition.strip():
            extra = transition
        pitch = _wix_pitch(OPTION_WIX_FREE in chosen, email, observed + " " + extra)
        transition = " ".join(filter(None, [extra, pitch]))
    experience = ""
    if sbmc:
        experience = "We helped South Bay Music Conservatory with their website and online enrollment."
    elif examples:
        experience = f"We've built websites for other {peers}."

    capability = ""
    if both and reason == "booking":
        capability = f"We could connect those bookings with {signup} so you can manage both in one place."
    elif both and reason == "enrollment":
        capability = f"As part of that, {audience} could choose a time online, and you could manage everything in one place."
    elif both:
        capability = f"We could bring online {signup} and booking together on your website so you can manage both in one place."
    elif book and reason == "booking":
        capability = "You could set your availability in one place and spend less time going back and forth about dates."
    elif enroll and reason == "enrollment":
        capability = "You could keep each inquiry and the details that follow in one place, so you can quickly see who needs a reply."
    elif enroll:
        capability = f"We can also help simplify online inquiries and {signup}, keeping everything organized in one place."
    elif book:
        booking = "book online" if audience == "customers" else f"book {activity} online"
        capability = f"We can also make it easier for {audience} to {booking} and for you to manage your schedule."
    budget = "We're flexible on pricing and can work around what you need and what fits your budget." if OPTION_FLEXIBLE_SCOPE in chosen else ""
    if budget and WIX_OPTIONS.intersection(chosen):
        budget = "We can tailor the website project to your budget and quote any extra services separately."
    if email and capability and reason not in ("enrollment", "booking") and audience != "customers":
        if book:
            capability += f" You could choose which times to make available for {activity}."
        elif enroll:
            capability += " That way, you’d have the details you need when you follow up."
    if not email:
        if sbmc:
            closing = "Would you like me to send you a link to their website?"
        elif examples:
            # The previous experience sentence already identifies the websites.
            closing = "Would you like me to send you a couple of examples?"
        else:
            closing = "Would you like me to send you a couple of examples of websites we've built?"
    else:
        if sbmc:
            action = "show you their site" if examples else "show you how it works"
        elif examples:
            action = "show you a couple of examples"
        elif reason in ("outdated", "no_website"):
            action = "share a few design ideas"
        elif reason in ("booking", "enrollment") or enroll or book:
            action = "walk you through a short demo"
        else:
            action = ""
        if action:
            closing = (f"Could I stop by for 15 minutes to {action}?" if tier.visit
                       else f"Could I {action} on a quick video call?")
        else:
            closing = ("I’d be happy to stop by for 15 minutes." if tier.visit
                       else "I’d be happy to chat over a quick video call.")
    sections = [intro, observed, transition, experience,
                " ".join(filter(None, [capability, budget])), closing]
    body = ("\n\n" if email else " ").join(filter(None, sections))
    return body + ("\n\nThanks,\nKetan\nmypontora.com" if email else "\n\nmypontora.com")

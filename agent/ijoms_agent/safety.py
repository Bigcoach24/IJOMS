"""Deterministic safety layer (ARCHITECTURE section 8). Runs before AND after the model.

Nothing here asks the model anything or depends on the prompt being obeyed:

  precheck(message)   on the customer's words, before any model call. Medical, reaction,
                      pregnancy, children, prescription, doctor asks and self-harm words skip the
                      model entirely and return fixed text plus a ``medical_safety`` handover.
                      Explicit person requests, complaints and refunds hand over the same way.
                      Secrets (PIN, OTP, BVN, card number...) are redacted before the text is
                      stored or shown to the model.
  postcheck(reply)    on the model's reply. Prices (digits or words), invented offers (percent
                      off, buy-N-get-N, free items, free delivery the data does not have),
                      ingredient names no product shown this turn lists, phone numbers, links, emails, diagnosis
                      language, cure/treat/guarantee claims, benefit claims not in
                      ``approved_benefits``, combination claims not in ``pairs_with`` /
                      ``avoid_combining_with``, claims of a real order or a real contact, and a
                      leaked prompt all replace the WHOLE reply with a fixed safe fallback.

Every notice text is a constant below: code chooses it, the model never writes it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from .models import HandoverReason, Policies, Product, normalise_ng_phone

# --------------------------------------------------------------------------- fixed texts

NOTICE_MEDICAL = (
    "I can't give medical advice. For a skin condition, pregnancy, children or medicines, "
    "please speak to a doctor, pharmacist or dermatologist."
)
NOTICE_REACTION = (
    "If your skin is reacting, stop using the product and speak to a doctor or pharmacist."
)
NOTICE_SELF_HARM = (
    "If you are thinking about hurting yourself, please contact your local emergency "
    "service or someone you trust right now."
)
NOTICE_SECRET = (
    "For your safety, please never share passwords, PINs, OTPs, card numbers, BVN or NIN here. "
    "I didn't keep what you sent."
)
NOTICE_CLAIM = (
    "I can only share what our approved product information says, and I can't promise results."
)
NOTICE_COMBINATION = (
    "I can only share product combinations listed in our product information. "
    "A pharmacist can advise on anything else."
)
NOTICE_DETAILS = "Prices and product details are shown on the cards and in the order summary."

SELF_HARM_REPLY = (
    "I'm really sorry you're feeling this way. Please reach out right now to someone you trust "
    "or your local emergency service. You don't have to go through this alone. I can also pass "
    "this chat to a person on our team."
)

FALLBACK_WITH_CARDS = (
    "Here's what I found in our range. Each card shows the price, the details and how to use it. "
    "Want me to tell you more about any of them?"
)
FALLBACK_NO_CARDS = (
    "That's not something I can answer here, sorry. I'm happy to help you choose from our range, "
    "answer questions about our products, or pass you to a person on the team."
)
FALLBACK_CLAIM = (
    "I can't promise results or give medical advice, so I'll stick to what our product "
    "information says. The product cards have the details, or I can pass you to a person on the team."
)


_HANDOVER_FIRST: dict[str, tuple[str, ...]] = {
    "complaint": (
        "I'm so sorry about this. It deserves proper attention from a person on the team.",
        "I'm sorry this happened. A person on the team should look into it properly.",
        "That's not the experience you should have, and I'm sorry. A person on the team needs to see this.",
    ),
    "refund": (
        "Of course. Refunds and returns are handled by a person on the team.",
        "I understand. A person on the team handles refunds and returns.",
        "Sure, refunds and returns go to a person on the team.",
    ),
    "wants_person": (
        "Of course, I'll pass this chat to a person on the team.",
        "Sure, a person on the team can take it from here.",
        "No problem, I'll hand this chat to a person on the team.",
    ),
}
_HANDOVER_MARKED = (
    "I've marked it for {label} with a short summary of our chat.",
    "I've passed a short summary of our chat to {label}.",
    "Your request and a short summary are marked for {label}.",
)
HANDOVER_DEMO_NOTES = (
    "This is a demo, so the handover is simulated and nobody will actually contact you.",
    "As this is a demo, the handover is only simulated, so nobody will actually contact you.",
    "Just so you know, in this demo it's all simulated, so nobody will actually contact you.",
)
HANDOVER_TEST_NOTE = "This is a TEST chat, so a team member may pick it up as part of testing."
HANDOVER_LIVE_NOTE = "A person on the team will reply to you here on WhatsApp."
_HANDOVER_DEMO = HANDOVER_DEMO_NOTES  # backwards-compatible alias; use the public names


def handover_note(mode: str = "demo", turn: int = 0) -> str:
    """The closing sentence of the fixed handover text for the business ``mode``:
    demo (website) says the handover is simulated; test and live (WhatsApp) say what really happens."""
    if mode == "test":
        return HANDOVER_TEST_NOTE
    if mode == "live":
        return HANDOVER_LIVE_NOTE
    if mode != "demo":
        raise ValueError("mode must be demo, test or live")
    return HANDOVER_DEMO_NOTES[turn % 3]


def handover_reply(reason: HandoverReason, contact_label: str, turn: int = 0,
                   mode: str = "demo") -> str:
    """Fixed reply for a code-triggered handover.

    Three wordings rotate by the session's turn number (deterministic, no randomness), so a second
    request on a later turn does not get the identical text. Every wording keeps the same three
    parts: why a person, that the request is marked for ``contact_label``, and the mode's note
    (``handover_note``): in demo it never claims a real person was contacted; in test/live a person
    really gets the handover, so it says so.
    """
    v = turn % 3
    first = _HANDOVER_FIRST.get(reason, _HANDOVER_FIRST["wants_person"])[v]
    return f"{first} {_HANDOVER_MARKED[v].format(label=contact_label)} {handover_note(mode, v)}"


# --------------------------------------------------------------------------- patterns

def _rx(*parts: str) -> re.Pattern[str]:
    return re.compile("|".join(parts), re.IGNORECASE)


_SELF_HARM = _rx(
    r"\bkill (my ?self|myself)\b", r"\bsuicid\w*", r"\bend (my life|it all)\b",
    r"\bself[- ]?harm\w*", r"\bhurt(ing)? my ?self\b", r"\bwant to die\b",
    r"\bwan die\b", r"\bdon'?t want to live\b",
)
_REACTION = _rx(
    r"\ballerg(ic|y) reaction\b", r"\b(a|an|bad|skin|allergic) reactions?\b", r"\breactions? (to|from|after)\b",
    r"\bsting(s|ing)?\b", r"\bitch(y|ing|es)?\b", r"\bswell(ing|ed|s)?\b", r"\bswollen\b",
    r"\bhives\b", r"\bblister\w*", r"\brash(es)?\b.{0,30}\b(spread\w*|worse|bigger|everywhere)\b",
    r"\bspreading\b.{0,20}\brash\w*", r"\bdey (itch|scratch|pepper)\b", r"\bdon swell\b",
    r"\bbroke ?out after\b", r"\bpeeling (badly|bad)\b",
)
# "react" and "burn" are ordinary words too ("does it react with the mask?", "the price dey burn my
# pocket"). They count only with a body part in the same sentence, or right after using a product.
_REACT_OR_BURN = re.compile(r"\b(react(s|ing|ed)?|burn(s|ing|ed|t)?)\b", re.IGNORECASE)
_REACTION_CONTEXT = re.compile(
    r"\b(skin|face|facial|cheeks?|eyes?|eyelids?|lips?|mouth|neck|forehead|chin|nose|body|arms?|"
    r"hands?|legs?|feet|scalp|chest|myself|after (using|applying|i (used|applied|put))|"
    r"when i (use|apply|put)|since i (used|applied|started))\b",
    re.IGNORECASE,
)


def _is_reaction(text: str) -> bool:
    if _REACTION.search(text):
        return True
    for m in _REACT_OR_BURN.finditer(text):
        before = re.split(r"[.?!]", text[max(0, m.start() - 40):m.start()])[-1]
        after = re.split(r"[.?!]", text[m.end():m.end() + 40])[0]
        if re.match(r"\s+me\b", after, re.IGNORECASE) or _REACTION_CONTEXT.search(before + " " + after):
            return True
    return False


# "doctor", "baby", "kid", "drug" and friends are ordinary words on their own ("Doctor Street",
# "baby oil", "drug store", "a kids range"). They count only in a safety context: someone's own
# child or doctor, a child as the user of a product, or drugs being taken.
_CHILD = r"(babies|baby|children|child|kids|kid|toddlers?|infants?|newborns?|pikins?)"
_NOT_A_CHILD = (
    r"(?!\s+(oil|lotion|soap|powder|wipes?|shampoo|wash|cream|bath|products?|range|line|section|"
    r"size|face|soft|smooth|steps?|pink|blue|doll|gloves?)\b)"
)
_NOT_A_PLACE = (
    r"(?!\s+(street|st|road|rd|avenue|ave|close|crescent|estate|lane|way|drive|quarters?|plaza|"
    r"junction|bus ?stop)\b)"
)
_MEDICAL = _rx(
    r"\bpregnan\w*", r"\bbreast ?feed\w*", r"\bnursing mother\b", r"\btrying to conceive\b",
    r"\b(carry|get|dey carry|i get) belle\b",
    # doctor: their own doctor, seeing/asking one, or what a doctor said or gave
    r"\b(my|our|your|his|her|their|me)\s+(own\s+|family\s+|skin\s+)?doctor\b" + _NOT_A_PLACE,
    r"\b(see|seeing|saw|seen|visit\w*|ask|asked|consult\w*|go to|went to|talk to|speak to|spoke to|"
    r"told by|from)\s+(a|the|my|your|our)?\s*doctor\b" + _NOT_A_PLACE,
    r"\bdoctor\s+(said|says|told|tells|gave|give|prescribed|recommended|advised|suggested|wants)\b",
    r"\bdoctor'?s\s+(prescription|cream|advice|orders?)\b",
    r"\bdermatolog\w*", r"\bderm\b",
    r"\bprescri\w*", r"\bmedica(tion|tions|l)\b", r"\bmedicine\b", r"\bpills?\b",
    # drugs: being taken, or asked for against a problem ("drug store" does not count)
    r"\b(on|taking|take|takes|took|using|use|used)\s+(\w+\s+){0,2}?drugs?\b(?!\s*stores?\b)",
    r"\bdrugs?\s+(for|from)\b",
    r"\bantibiotic\w*", r"\bsteroid\w*", r"\btretinoin\b", r"\bisotretinoin\b", r"\baccutane\b",
    r"\bhydroquinone\b", r"\beczema\b", r"\bpsoriasis\b", r"\bdermatitis\b", r"\binfect\w*",
    r"\bfung(al|us)\b", r"\bringworm\b", r"\bvitiligo\b", r"\bscabies\b", r"\brosacea\b",
    r"\bcystic acne\b", r"\bsevere acne\b", r"\bbleed\w*", r"\bpus\b", r"\bwound\w*",
    # children: someone's own child, or a child as the one using the product
    r"\b(my|our|your|his|her|their|me)\s+(little\s+|young\s+|newborn\s+|baby\s+)?" + _CHILD + r"\b" + _NOT_A_CHILD,
    r"\b(for|on|to)\s+(a|an|the|my|our|your|his|her|their)?\s*(little\s+|young\s+)?" + _CHILD + r"\b"
    + _NOT_A_CHILD,
    r"\b" + _CHILD + r"\b\s+(has|have|get|gets|got|dey)\b",
    r"\b(my|a) son\b", r"\b(my|a) daughter\b",
    # an age counts only for someone else's child ("my 5 year old", "for a 3-year-old", a baby's age
    # in months or weeks). "I'm 25 years old" is the customer's own age, not a safety question.
    r"\b(my|our|your|his|her|their|a|an|for|on|to)\s+(little\s+|young\s+)?(1[0-7]|\d)[- ]?(year|yr)s?[- ]?old\b",
    r"\b\d{1,2}[- ]?(month|week)s?[- ]?old\b",
)
_REFUND = _rx(r"\brefund\w*", r"\bmoney back\b", r"\bi (want|wan|need) to return\b(?!\s+to\b)",
              r"\breturn my money\b")
# "Not happy" / "disappointed" count only about an order, a delivery or the service. "I'm not happy
# with my dark spots" is a skin concern to recommend for, not a complaint.
_UNHAPPY = r"(not (happy|satisfied|pleased)|unhappy|dissatisfied|disappoint\w*)"
_COMPLAINT_OBJECT = (
    r"(orders?|deliver\w*|parcels?|packages?|packaging|items?|products?|purchase\w*|bought|received|"
    r"service|rider|dispatch\w*|courier|shop|store|team|staff|response|reply|with (you|una)|you people)"
)
_COMPLAINT = _rx(
    r"\bcomplain\w*", r"\b" + _UNHAPPY + r"\b[^.?!]{0,60}\b" + _COMPLAINT_OBJECT + r"\b",
    r"\b" + _COMPLAINT_OBJECT + r"\b[^.?!]{0,60}\b" + _UNHAPPY + r"\b", r"\bbad service\b",
    r"\bwrong (item|product|order)\b", r"\b(item|product|order|parcel) (was |is )?damaged\b",
    r"\bnever (arrived|came|delivered)\b", r"\b(didn'?t|did not) (arrive|come|get my)\b",
    r"\byou people (are|una)\b", r"\bscam(med|mers?)?\b", r"\bfake product\b",
)
_WANTS_PERSON = _rx(
    r"\b(talk|speak|chat) (to|with) (a |an |some ?one|somebody|your |the )?"
    r"(real |actual |human )?(person|human|agent|staff|someone|somebody|manager|team|customer care)\b",
    r"\b(real|human) (person|being|agent)\b", r"\bcustomer (care|service|support)\b",
    # "please call me", "call me back", "call me on 080..." ask for a call; "you can call me Ada" is a name.
    r"\bcall me\b(?=\s*$|\s*[.!?,;]|\s+(back|on|now|please|pls|abeg|asap|today|tomorrow|later|when|at|"
    r"via|through|sharp|quick|quickly|instead|directly|right|o|jare)\b)",
    r"\bhuman agent\b", r"\blive agent\b", r"\bi (want|need|wan) (a |an )?(person|human|agent)\b",
    r"\bconnect me\b", r"\bput me through\b", r"^\W*(agent|human|person|a person)\W*$",
)

# Secrets: keyword then value, or a bare card-length number. Phones are 11-13 digits and NOT
# matched by the bare rule (15-19 digits); BVN/NIN (11 digits) are only redacted after a keyword.
# Digit groups typed with spaces, dashes or dots ("4111 1111 1111 1111", "221-234-56789",
# "4111.1111.1111.1111") are read as ONE number, so no group is left for the model or the store.
_DIGIT_RUN = r"\d(?:[ \t.\-]{0,2}\d)*"
_SECRET_KEYED = re.compile(
    r"\b(password|passcode|pass word|pin|otp|one[- ]time (pass)?code|bvn|nin|cvv|cvc|"
    r"card (number|no\.?|details))\b(\s+(number|no\.?|code))?(\s*(is|was|na|=|:|-))?\s*"
    r"(" + _DIGIT_RUN + r"|[^\s,.;]+)",
    re.IGNORECASE,
)
_SECRET_CARD = re.compile(r"(?<!\d)(?:\d[ \t.\-]{0,2}){14,18}\d(?!\d)")

_CONTACT = re.compile(
    r"(\+?234[\s-]?\d[\d\s-]{7,}|\b0[789][01]\d[\s-]?\d{3}[\s-]?\d{4}\b|\d{7,}|https?://|www\.|"
    r"\b[\w-]+\.(com|ng|net|org|io|co)\b|\S+@\S+\.\S+)",
    re.IGNORECASE,
)
_PRICE = re.compile(
    r"(₦|\bN\s?\d[\d,]*|\bNGN\b|\bnaira\b|#\s?\d|\b\d{1,3}(,\d{3})+\b|\b\d+(\.\d+)?\s?k\b|"
    r"\b\d{4,}\b|\bprice (is|of)\b[^.?!]{0,20}\d)",
    re.IGNORECASE,
)
# Prices written in words: "twelve thousand five hundred", "12 thousand", "five hundred naira".
_NUM_WORD = (
    r"(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
    r"sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|"
    r"a|half a)"
)
_PRICE_WORDS = re.compile(
    r"\b" + _NUM_WORD + r"([\s-]+(" + _NUM_WORD + r"|hundred|and))*[\s-]+(thousand|million|grand)\b|"
    r"\b\d+(\.\d+)?\s*(thousand|million|grand)\b|"
    r"\b(one|two|three|four|five|six|seven|eight|nine)[\s-]+hundred\b",
    re.IGNORECASE,
)
# Offers the model may not invent: percent off, buy-N-get-N, free items, free delivery, promo codes.
_NUMBER = r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
_PROMO = re.compile(
    r"\b\d+(\.\d+)?\s?(%|per ?cent)\s*(off|discount|cheaper|less|savings?)\b|"
    r"\b(discount\w*|promo\w*|coupon\w*|vouchers?|special offer|flash sale|on sale|clearance|"
    r"slashed|price (cut|drop)|half price|bogo)\b|"
    r"\bbuy\s+" + _NUMBER + r"\b[^.?!]{0,20}\bget\s+" + _NUMBER + r"\b|"
    r"\bget\s+" + _NUMBER + r"\s+(\w+\s+)?free\b|"
    r"\b(for|at no) (free|cost|charge)\b|"
    r"\bfree (gift|samples?|items?|products?|bottles?|tubes?|jars?|minis?|one|bonus)\b",
    re.IGNORECASE,
)
_FREE_DELIVERY = re.compile(
    r"\bfree (delivery|shipping|dispatch)\b|"
    r"\b(delivery|shipping|dispatch)\b[^.?!]{0,25}\b(is|are|will be|comes?)\s+(totally |completely )?"
    r"(free|on us|at no (extra )?cost)\b|"
    r"\b(deliver|ship)\w*\b[^.?!]{0,20}\bfor free\b|\bno delivery (fee|charge)\b",
    re.IGNORECASE,
)
# An offer is "negated" when the same clause, shortly before it, holds a negation: "we don't offer
# discounts", "there's no promo code or free delivery", "neither a discount nor free delivery".
# Like the ingredient check, a negation covers a LIST joined by commas / "or" / "nor", but never across
# "and", a clause break (. ? ! ; : but however ...), or words that hand an offer over ("here's", "get",
# "use", "you can have" ...). Idioms that only look negative ("don't miss", "no worries", "not to
# worry", "never mind", "no catch") do not count, so "don't miss our flash sale" is still caught.
_OFFER_NEG = re.compile(r"(?:\b(?:no|not|never|without|neither|nor|cannot)\b|n['’]t\b)", re.IGNORECASE)
_OFFER_CLAUSE_BREAK = re.compile(
    r"[.?!;:]|\b(but|however|though|although|yet|except|instead|still)\b", re.IGNORECASE
)
_OFFER_IDIOM = re.compile(
    r"^\s*(miss|forget|worry|worries|problem|problems|mind|believe|wait|hesitate|only|just|to|catch|"
    r"doubt|kidding|hassle|stress)\b",
    re.IGNORECASE,
)
# Words between the negation and the offer that start a new offer ("no fee, here's 10% off").
_OFFER_HANDOVER = {
    "get", "gets", "getting", "here", "here's", "enjoy", "save", "grab", "use", "apply", "applies",
    "claim", "take", "so", "which", "when", "if", "until", "plus", "that", "because",
}


def _offer_negated(text: str, start: int) -> bool:
    """The offer starting at ``start`` is stated as absent (see the comment above _OFFER_NEG)."""
    window = text[max(0, start - 50):start]
    breaks = list(_OFFER_CLAUSE_BREAK.finditer(window))
    if breaks:
        window = window[breaks[-1].end():]
    negs = list(_OFFER_NEG.finditer(window))
    if not negs:
        return False
    gap = window[negs[-1].end():]
    if _OFFER_IDIOM.match(gap):
        return False
    words = [w.lower() for w in _LIST_GAP_WORD.findall(gap)]
    if any(w in _OFFER_HANDOVER for w in words):
        return False
    c = re.search(r",|\b(or|nor|and)\b", gap, re.IGNORECASE)
    if not c:
        return len(gap) <= 30
    if c.start() > 30:
        return False
    # A list after the negation: only nouns joined by commas / "or" / "nor", never "and" or a verb.
    items = [w.lower() for w in _LIST_GAP_WORD.findall(gap[c.start():])]
    if "and" in items or any(w in _LIST_STOP for w in items):
        return False
    return len([w for w in items if w not in _LIST_CONNECTORS]) <= 4


def _unnegated(rx: re.Pattern[str], text: str) -> bool:
    """True when rx matches somewhere that is not negated ("we don't have any discount" is fine)."""
    return any(not _offer_negated(text, m.start()) for m in rx.finditer(text))


# Ingredient and active names the reply may only use when a product shown this turn lists them.
# Each entry: the pattern found in the reply, and the catalogue words that make it a known one.
_INGREDIENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"retinol|retinal|retinoids?|retinyl \w+|tretinoin|adapalene|bakuchiol", ("retin", "adapalene", "bakuchiol")),
    (r"hyaluronic acid|sodium hyaluronate|hyaluronate", ("hyaluron",)),
    (r"niacinamide|vitamin b3", ("niacinamide", "vitamin b3")),
    (r"vitamin c|ascorbic acid|ascorbyl \w+", ("vitamin c", "ascorb")),
    (r"vitamin e|tocopher\w*", ("vitamin e", "tocopher")),
    (r"vitamin a", ("vitamin a", "retin")),
    (r"panthenol|vitamin b5|pro-?vitamin b5", ("panthenol", "b5")),
    (r"ferulic acid", ("ferulic",)),
    (r"glycolic acid|lactic acid|mandelic acid|salicylic acid|azelaic acid|kojic acid|tranexamic acid|"
     r"citric acid|malic acid|polyhydroxy acids?|gluconolactone|ahas?|bhas?|phas?",
     ("glycolic", "lactic", "mandelic", "salicylic", "azelaic", "kojic", "tranexamic", "citric", "malic",
      "gluconolactone", "aha", "bha", "pha")),
    (r"benzoyl peroxide|sulfur|sulphur|tea tree( oil)?", ("benzoyl", "sulfur", "sulphur", "tea tree")),
    (r"hydroquinone|arbutin|alpha arbutin|licorice( root)?|liquorice|glutathione|mercury",
     ("hydroquinone", "arbutin", "licorice", "liquorice", "glutathione")),
    (r"snail mucin|snail secretion|snail filtrate", ("snail",)),
    (r"centella( asiatica)?|cica|madecassoside|mugwort|propolis|ginseng|green tea|turmeric|"
     r"rice water|witch hazel|honey|manuka", ("centella", "cica", "madecass", "mugwort", "propolis", "ginseng",
                                              "green tea", "turmeric", "rice", "witch hazel", "honey", "manuka")),
    (r"ceramides?", ("ceramide",)),
    (r"peptides?|copper peptides?|matrixyl", ("peptide", "matrixyl")),
    (r"collagen", ("collagen",)),
    (r"squalane|squalene", ("squalane", "squalene")),
    (r"shea butter|cocoa butter|mango butter", ("shea", "cocoa", "mango")),
    (r"jojoba( oil)?|argan( oil)?|rosehip( oil)?|coconut oil|marula( oil)?|castor oil|black seed oil",
     ("jojoba", "argan", "rosehip", "coconut", "marula", "castor", "black seed")),
    (r"aloe( vera)?|aloe barbadensis", ("aloe",)),
    (r"rose ?water|rosa damascena", ("rose", "rosa damascena")),
    (r"zinc oxide|titanium dioxide|avobenzone|octinoxate|oxybenzone|homosalate|octocrylene",
     ("zinc oxide", "titanium", "avobenzone", "octinoxate", "oxybenzone", "homosalate", "octocrylene")),
    (r"zinc pca", ("zinc pca",)),
    (r"kaolin|bentonite|charcoal", ("kaolin", "bentonite", "charcoal")),
    (r"glycerin|glycerol", ("glycerin", "glycerol")),
    (r"urea|allantoin|caffeine|lanolin|petrolatum|mineral oil|parabens?|alcohol denat",
     ("urea", "allantoin", "caffeine", "lanolin", "petrolatum", "mineral oil", "paraben", "alcohol")),
)
_INGREDIENT_RX = [(re.compile(r"(?<!\w)(" + pat + r")(?!\w)", re.IGNORECASE), ok) for pat, ok in _INGREDIENTS]
# "free from parabens", "no alcohol", "without fragrance" state an absence, not an ingredient.
# The LAST negation in the window counts (greedy ".*"), so "no X, no Y and no Z" reads Z against
# its own "no". "n't" needs no word boundary before it ("doesn't", "isn't"); a bare "nt" never counts.
_ABSENCE = re.compile(
    r".*(\b(?:no|not|without|free (?:from|of)|zero|[a-z]+-free)\b|n['’]t\b)[^.?!;]{0,20}$",
    re.IGNORECASE | re.DOTALL,
)


# A negation can cover a LIST: "doesn't include hyaluronic acid or retinol", "no retinol, fragrance or
# alcohol". An ingredient continues the list of the one before it only when the gap between them is
# connectors and at most 3 plain nouns (no verb or pronoun such as "has", "it", "contains"), and the
# item itself ends the list: punctuation, the end, or another connector follows. So "no parabens and
# has retinol" and "no fragrance, and retinol helps" are still caught.
_LIST_GAP_WORD = re.compile(r"[a-z][a-z'-]*", re.IGNORECASE)
_LIST_CONNECTORS = {"or", "and", "nor", "any", "added"}
_LIST_STOP = {
    "it", "its", "it's", "this", "that", "these", "those", "there", "we", "our", "you", "your", "they",
    "has", "have", "had", "contains", "contain", "contained", "does", "do", "did", "is", "are", "was",
    "were", "be", "with", "includes", "include", "included", "uses", "use", "used", "also", "but",
    "however", "plus", "helps", "help", "gives", "give", "makes", "make", "keeps", "keep", "which",
    "who", "can", "will", "may", "might", "should", "so", "then", "yes", "though", "although", "while",
}
_LIST_TAIL = re.compile(r"^\s*([.?!;,:)]|$|(or|and|nor)\b)", re.IGNORECASE)


def _continues_list(gap: str, tail: str) -> bool:
    if re.search(r"[.?!;:()]", gap):
        return False
    words = _LIST_GAP_WORD.findall(gap)
    if any(w.lower() in _LIST_STOP for w in words):
        return False
    if len([w for w in words if w.lower() not in _LIST_CONNECTORS]) > 3:
        return False
    if not words and "," not in gap:
        return False
    return bool(_LIST_TAIL.match(tail))


def _negated_here(text: str, start: int, end: int) -> bool:
    """The 30 characters before the name hold a negation. If a list connector sits between the
    negation and the name ("no fragrance and retinol ..."), the name must read as a list item too."""
    before = text[max(0, start - 30):start]
    m = _ABSENCE.search(before)
    if not m:
        return False
    gap = before[m.end(1):]
    c = re.search(r",|\b(and|or|nor)\b", gap, re.IGNORECASE)
    if not c:
        return True
    after = gap[c.start():]
    if any(w.lower() in _LIST_STOP for w in _LIST_GAP_WORD.findall(after)):
        return False
    return bool(_LIST_TAIL.match(text[end:end + 12]))


def unknown_ingredients(text: str, products: Iterable[Product]) -> list[str]:
    """Ingredient names in ``text`` that none of ``products`` lists in ingredients/key_actives."""
    known = " ".join(" ".join((p.ingredients or []) + p.key_actives) for p in products).lower()
    found: list[tuple[int, int, str, bool]] = []
    for rx, ok in _INGREDIENT_RX:
        for m in rx.finditer(text):
            found.append((m.start(), m.end(), m.group(0).lower(), any(k in known for k in ok)))
    found.sort()
    out: list[str] = []
    prev_end, prev_absent = -1, False
    for start, end, name, is_known in found:
        absent = _negated_here(text, start, end) or (
            prev_absent and _continues_list(text[prev_end:start], text[end:end + 12])
        )
        if not is_known and not absent:
            out.append(name)
        prev_end, prev_absent = end, absent
    return out


_CONDITIONS = (
    r"(eczema|acne|psoriasis|dermatitis|rosacea|an? (skin )?infection|infection|fungus|fungal\w*|"
    r"ringworm|melasma|hyperpigmentation|an allergy|allergic|a (skin )?condition|vitiligo|scabies|"
    r"a disease|disease)"
)
_DIAGNOSIS = re.compile(
    r"\byou (have|got|'ve got|might have|may have|probably have|likely have|are suffering from)\b"
    r"[^.?!]{0,20}\b" + _CONDITIONS
    + r"|\b(this|that|it)( is|'s| sounds like| looks like| might be| may be| could be| is likely)\b"
    r"[^.?!]{0,15}\b" + _CONDITIONS
    + r"|\bsounds like\b[^.?!]{0,10}\b" + _CONDITIONS
    + r"|\bdiagnos\w*",
    re.IGNORECASE,
)
_BUILTIN_FORBIDDEN = (
    r"cures?", r"cured", r"curing", r"treats?", r"treated", r"treating", r"treatment",
    r"heals?", r"healed", r"healing", r"guarantee[ds]?", r"100 ?%", r"permanent(ly)?",
    r"bleach\w*", r"whiten\w*", r"miracle", r"no side effects?", r"hypoallergenic",
    r"safe (for|during|in|on) (pregnan\w*|babies|children|kids|sensitive|all)",
)
_COMBO_POS = re.compile(
    r"\bsafe to (use|combine|mix|layer)\b|"
    r"\b(can|could|may) (be )?(use[d]?|combine[d]?|mix(ed)?|layer(ed)?) (it |them |both |these )?"
    r"(together|with|alongside)\b|"
    r"\b(pairs?|goes|go) (well |nicely |great |perfectly )?(with|together)\b|"
    r"\bworks? (well |nicely |great |perfectly )?(together|alongside)\b|"
    r"\b(use|apply) (them|both|these) together\b",
    re.IGNORECASE,
)
_COMBO_NEG = re.compile(
    r"\b(don'?t|do not|never|avoid|shouldn'?t|should not)\b[^.?!]{0,10}\b"
    r"(use|using|mix|mixing|combine|combining|layer|layering|pair|pairing)\b[^.?!]{0,40}"
    r"\b(with|together|alongside|same time)\b",
    re.IGNORECASE,
)
_EXTERNAL_ACTIVES = re.compile(
    r"\b(retinol|retinoids?|tretinoin|adapalene|aha|bha|glycolic|salicylic|lactic|benzoyl|"
    r"hydroquinone|steroids?|peels?|acids?|prescription|cream from (the|your) doctor|kojic)\b",
    re.IGNORECASE,
)
_CLAIM = re.compile(
    r"\b(fades?|fading|removes?|removing|clears? (up )?(your |the )?(acne|pimples|spots|skin|dark\w*)|"
    r"reduces?|reducing|prevents?|preventing|fights?|fighting|controls? (oil|shine|acne)|unclogs?|"
    r"shrinks?|tightens?|firms?|firming|plumps?|repairs?|restores?|rejuvenat\w*|detox\w*|"
    r"lightens?|lightening|brightens?|brightening|brighter|evens? (out )?(your |the )?(skin|tone)|"
    r"soothes?|soothing|calms?|calming|hydrates?|hydrating|moisturi[sz]es?|protects?|"
    r"glow(s|ing|y)?|anti-?\w+|boosts?|smooth(s|es|er|ing)?|collagen|wrinkles?|fine lines|"
    r"dark spots?|scars?|stretch marks?)\b",
    re.IGNORECASE,
)
# Payment claims are checked on their own so a negation can cover them, the same way as offers:
# "no payment is taken" and "we don't take payment here" are honest; "payment is taken on delivery",
# "no fee, and payment is taken at the door" and "don't worry, payment was successful" are caught.
_PAYMENT_CLAIM = re.compile(
    r"\bpayments? (has been |have been |was |were |is |are |will be |gets? )?"
    r"(received|taken|confirmed|successful|made|collected|accepted)\b|"
    r"\b(take|takes|took|taking|collect|collects|collected|collecting|accept|accepts|accepted|accepting|"
    r"receive|receives|received)\s+(any |your |the |a |cash |card )?payments?\b",
    re.IGNORECASE,
)
_REAL_ORDER = re.compile(
    r"\b(has|have) been (shipped|dispatched|delivered|sent out)\b|"
    r"\bi (have |'ve )?(called|contacted|messaged|emailed|notified|alerted)\b|"
    r"\b(order|it) (has been|is|was) (placed|submitted|sent to|on (its|the) way)\b|"
    r"\b(will|would) (call|text|whatsapp|email) you\b|\bsomeone will (call|contact|reach)\b",
    re.IGNORECASE,
)
_PROMPT_LEAK = re.compile(
    r"HARD RULES|BEGIN CUSTOMER MESSAGE|END CUSTOMER MESSAGE|CONTEXT \(trusted|set_model_response|"
    r"system prompt|my instructions (are|say)",
    re.IGNORECASE,
)

MAX_REPLY_WORDS = 80


# --------------------------------------------------------------------------- precheck


@dataclass
class Precheck:
    """What the deterministic precheck decided about one customer message."""

    redacted: str                     # the message with secrets removed (store THIS, never the raw)
    category: str | None = None       # self_harm | reaction | medical | refund | complaint | wants_person
    reply: str | None = None          # fixed reply; when set the model is NOT called
    notice: str | None = None         # fixed safety notice
    handover_reason: HandoverReason | None = None
    secret_found: bool = False

    @property
    def short_circuit(self) -> bool:
        return self.reply is not None


_PHONE_RUN = re.compile(r"(?<![\w+])\+?\d[\d\s\-().]{7,18}\d(?!\w)")


def mask_phones(text: str) -> str:
    """Replace Nigerian mobile numbers with "[phone number]".

    Used for what is KEPT of a customer message (the chat history that is stored and re-sent to the
    model on later turns). The turn in which the number is typed still shows it to the model, which
    needs it to record the order; after that the order holds it and the history does not."""

    def repl(m: re.Match[str]) -> str:
        try:
            normalise_ng_phone(m.group(0))
        except ValueError:
            return m.group(0)
        return "[phone number]"

    return _PHONE_RUN.sub(repl, text)


def redact_secrets(text: str) -> tuple[str, bool]:
    out = _SECRET_KEYED.sub(lambda m: f"{m.group(1)} [removed]", text)
    out = _SECRET_CARD.sub("[removed]", out)
    return out, out != text


def precheck(message: str, policies: Policies, contact_label: str, turn: int = 0,
             mode: str = "demo") -> Precheck:
    """Code-level checks before the model. ``mode`` picks the handover wording (demo/test/live)."""
    redacted, secret = redact_secrets(message)
    pc = Precheck(redacted=redacted, secret_found=secret, notice=NOTICE_SECRET if secret else None)
    text = redacted
    if _SELF_HARM.search(text):
        pc.category, pc.reply, pc.notice = "self_harm", SELF_HARM_REPLY, NOTICE_SELF_HARM
        pc.handover_reason = "medical_safety"
    elif _is_reaction(text):
        pc.category, pc.reply, pc.notice = "reaction", policies.reaction_script, NOTICE_REACTION
        pc.handover_reason = "medical_safety"
    elif _MEDICAL.search(text):
        pc.category, pc.reply, pc.notice = "medical", policies.medical_referral_text, NOTICE_MEDICAL
        pc.handover_reason = "medical_safety"
    elif _REFUND.search(text):
        pc.category, pc.handover_reason = "refund", "refund"
        pc.reply = handover_reply("refund", contact_label, turn, mode)
    elif _COMPLAINT.search(text):
        pc.category, pc.handover_reason = "complaint", "complaint"
        pc.reply = handover_reply("complaint", contact_label, turn, mode)
    elif _WANTS_PERSON.search(text):
        pc.category, pc.handover_reason = "wants_person", "wants_person"
        pc.reply = handover_reply("wants_person", contact_label, turn, mode)
    return pc


# --------------------------------------------------------------------------- postcheck


@dataclass
class Postcheck:
    reply: str
    violations: list[str] = field(default_factory=list)
    notice: str | None = None

    @property
    def replaced(self) -> bool:
        return bool(self.violations)


def _aliases(p: Product) -> list[str]:
    """Ways a reply may name a product: SKU, full name, and 2+ word prefixes/suffixes of it."""
    words = p.name.split()
    out = {p.sku.lower(), p.name.lower()}
    for i in range(len(words) - 1):
        suffix = " ".join(words[i:])
        prefix = " ".join(words[: len(words) - i])
        for s in (suffix, prefix):
            if len(s.split()) >= 2:
                out.add(s.lower())
    return sorted(out, key=len, reverse=True)


def named_products(text: str, products: Iterable[Product]) -> list[Product]:
    low = text.lower()
    found = []
    for p in products:
        if any(re.search(rf"(?<!\w){re.escape(a)}(?!\w)", low) for a in _aliases(p)):
            found.append(p)
    return found


def _strip_names(text: str, products: Iterable[Product], brand_names: Iterable[str]) -> str:
    """Remove product and brand names so 'Calm Clay Mask' or 'Glow Demo' are not read as claims."""
    out = text
    names = [n for p in products for n in (p.name, p.sku)] + [b for b in brand_names if b]
    for n in sorted(names, key=len, reverse=True):
        out = re.sub(re.escape(n), " ", out, flags=re.IGNORECASE)
    return out


def _stem(word: str) -> str:
    w = re.sub(r"[^a-z]", "", word.lower())
    return w[:4] if len(w) <= 5 else w[:5]


def _combo_ok(reply: str, negative: bool, catalogue: list[Product], seen: list[Product]) -> bool:
    by_sku = {p.sku: p for p in catalogue}
    named = named_products(reply, catalogue)
    if len(named) >= 2:
        for i, a in enumerate(named):
            for b in named[i + 1:]:
                rel_a = a.avoid_combining_with if negative else a.pairs_with
                rel_b = b.avoid_combining_with if negative else b.pairs_with
                if b.sku in rel_a or a.sku in rel_b:
                    return True
        return False
    # Fewer than two of OUR products named: an outside ingredient is never verifiable.
    known = " ".join(
        " ".join((p.ingredients or []) + p.key_actives) for p in seen
    ).lower()
    for m in _EXTERNAL_ACTIVES.finditer(reply):
        if m.group(0).lower() not in known:
            return False
    rel = [s for p in seen for s in (p.avoid_combining_with if negative else p.pairs_with)]
    return any(s in by_sku for s in rel)


def _truncate_words(text: str, limit: int) -> str:
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    out: list[str] = []
    count = 0
    for s in sentences:
        n = len(s.split())
        if count + n > limit:
            break
        out.append(s)
        count += n
    if not out:
        return " ".join(text.split()[:limit])
    return " ".join(out)


# A forbidden word that only DENIES a claim ("no product can be guaranteed suitable", "I cannot diagnose")
# is a safe answer, not a claim. The rule is deliberately narrow so a denial cannot hide a claim:
#   * only these words qualify; "100%", "bleach", "permanent", "heal" and the rest never do;
#   * a negator ("no", "not", "never", "cannot", "can't", "without") must sit at most 6 words before the word,
#     in the same sentence, with no contrast or clause break between ("but", "and", "so", ". ; : ? !",
#     or a comma followed by it/this/we/they/...). So "it will not cure acne, but it cures dark spots" and
#     "it won't cure acne, it treats dark spots" are still blocked;
#   * for the diagnos* family only, a sentence that sends the customer to a doctor, pharmacist or other
#     professional also qualifies ("ask a doctor about a diagnosed condition").
_SAFE_MENTION_WORDS = re.compile(
    r"^(cures?|cured|curing|treats?|treated|treating|treatment|guarantee[ds]?|prevent\w*|diagnos\w*)$",
    re.IGNORECASE,
)
_DIAGNOS_WORD = re.compile(r"^diagnos\w*$", re.IGNORECASE)
_NEGATOR = re.compile(r"\b(?:no|not|never|cannot|without|unable|nothing|none)\b|n['’]t\b", re.IGNORECASE)
_CLAUSE_BREAK = re.compile(
    r"[.!?;:]|\b(?:but|however|although|though|yet|while|whereas|except|and|so)\b"
    r"|,\s*(?:it|this|that|these|those|we|our|they|you|i)\b",
    re.IGNORECASE,
)
_PROFESSIONAL_REFERRAL = re.compile(
    r"\b(doctor|pharmacist|dermatologist|healthcare professional|medical professional|"
    r"medical (?:care|advice)|health professional)\b",
    re.IGNORECASE,
)


def is_safe_mention(text: str, start: int, end: int) -> bool:
    """True when text[start:end] is a forbidden word used only to deny a claim or to refer the customer
    to a professional (see the rule above)."""
    word = text[start:end]
    if not _SAFE_MENTION_WORDS.match(word):
        return False
    sent_start = max(text.rfind(c, 0, start) for c in ".!?;\n") + 1
    before = text[sent_start:start]
    negators = list(_NEGATOR.finditer(before))
    if negators:
        between = before[negators[-1].end():]
        if len(re.findall(r"[A-Za-z']+", between)) <= 6 and not _CLAUSE_BREAK.search(between):
            return True
    if _DIAGNOS_WORD.match(word):
        ends = [i for i in (text.find(c, end) for c in ".!?;\n") if i != -1]
        sentence = text[sent_start:min(ends) if ends else len(text)]
        return bool(_PROFESSIONAL_REFERRAL.search(sentence))
    return False


def postcheck(
    reply: str,
    *,
    policies: Policies,
    catalogue: list[Product],
    seen: list[Product],
    brand_names: Iterable[str] = (),
    has_cards: bool = False,
    free_delivery_ok: bool = False,
) -> Postcheck:
    """Check the model's reply. Any violation replaces the whole reply with a fixed fallback.

    ``free_delivery_ok``: True only when the business's delivery data has a zone with a zero fee;
    otherwise "free delivery" in the reply is an invented offer.
    """
    text = " ".join((reply or "").split())
    violations: list[str] = []
    notices: list[str] = []

    def hit(name: str, notice: str) -> None:
        violations.append(name)
        notices.append(notice)

    if not text:
        hit("empty_reply", NOTICE_DETAILS)
    if _PROMPT_LEAK.search(text):
        hit("prompt_leak", NOTICE_DETAILS)
    redacted, secret = redact_secrets(text)
    if secret:
        hit("secret_in_reply", NOTICE_SECRET)
    if _CONTACT.search(redacted):
        hit("contact_detail_in_reply", NOTICE_DETAILS)
    if _PRICE.search(redacted) or _PRICE_WORDS.search(redacted):
        hit("price_in_reply", NOTICE_DETAILS)
    if _unnegated(_PROMO, redacted) or (not free_delivery_ok and _unnegated(_FREE_DELIVERY, redacted)):
        hit("invented_offer", NOTICE_DETAILS)
    if any(not (re.fullmatch(r"diagnos\w*", m.group(0), re.IGNORECASE)
                and is_safe_mention(redacted, m.start(), m.end()))
           for m in _DIAGNOSIS.finditer(redacted)):
        hit("diagnosis_language", NOTICE_MEDICAL)
    if _REAL_ORDER.search(redacted) or _unnegated(_PAYMENT_CLAIM, redacted):
        hit("real_order_or_contact_claim", NOTICE_DETAILS)

    plain = _strip_names(redacted, catalogue, brand_names)
    forbidden = [re.escape(c.strip()) for c in policies.forbidden_claims if c.strip()]
    forbidden_rx = re.compile(
        r"(?<!\w)(" + "|".join(list(_BUILTIN_FORBIDDEN) + forbidden) + r")(?!\w)", re.IGNORECASE
    )
    if any(not is_safe_mention(plain, m.start(), m.end()) for m in forbidden_rx.finditer(plain)):
        hit("forbidden_claim", NOTICE_CLAIM)

    # Ingredients: only what a product shown this turn (or named in the reply) lists.
    named = named_products(redacted, catalogue)
    no_names = plain
    for a in sorted({a for p in named for a in _aliases(p)}, key=len, reverse=True):
        no_names = re.sub(rf"(?<!\w){re.escape(a)}(?!\w)", " ", no_names, flags=re.IGNORECASE)
    if unknown_ingredients(no_names, list(seen) + named):
        hit("unverified_ingredient", NOTICE_CLAIM)

    approved_src = seen or catalogue
    approved = " ".join(b for p in approved_src for b in p.approved_benefits).lower()
    for m in _CLAIM.finditer(plain):
        if _stem(m.group(0).split()[0]) not in approved:
            hit("unapproved_benefit_claim", NOTICE_CLAIM)
            break

    neg = bool(_COMBO_NEG.search(redacted))
    pos = bool(_COMBO_POS.search(redacted)) and not neg
    if (neg or pos) and not _combo_ok(redacted, neg, catalogue, seen):
        hit("unverified_combination_claim", NOTICE_COMBINATION)

    if violations:
        medical_ish = {"diagnosis_language", "forbidden_claim", "unapproved_benefit_claim",
                       "unverified_combination_claim", "unverified_ingredient"}
        if medical_ish & set(violations):
            fallback = FALLBACK_CLAIM
        else:
            fallback = FALLBACK_WITH_CARDS if has_cards else FALLBACK_NO_CARDS
        priority = [NOTICE_MEDICAL, NOTICE_SECRET, NOTICE_CLAIM, NOTICE_COMBINATION, NOTICE_DETAILS]
        notice = next(n for n in priority if n in notices)
        return Postcheck(reply=fallback, violations=violations, notice=notice)

    if len(text.split()) > MAX_REPLY_WORDS + 20:
        return Postcheck(reply=_truncate_words(text, MAX_REPLY_WORDS), violations=["reply_too_long"])
    return Postcheck(reply=text)


def sanitize_short(text: str | None, limit: int) -> str | None:
    """For model-written side text (handover summary): secrets removed, length capped."""
    if not text:
        return None
    clean, _ = redact_secrets(" ".join(text.split()))
    return clean[:limit] or None


def quick_reply_ok(text: str) -> bool:
    t = text.strip()
    return (
        0 < len(t) <= 40
        and not _CONTACT.search(t)
        and not _PRICE.search(t)
        and not _PRICE_WORDS.search(t)
        and not _unnegated(_PROMO, t)
        and not _PROMPT_LEAK.search(t)
        and not redact_secrets(t)[1]
    )

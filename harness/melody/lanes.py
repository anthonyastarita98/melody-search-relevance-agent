"""Query-shape lanes.

A category is a way the query is built, because that is what a strategy can move.
Kitchen versus beauty is a catalog fact. It does not change the analyzer, the
fuzziness, or which retriever runs. The shapes below are the ones that do,
taken from the shopping sample and from real category files.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

STOP = {"a", "an", "the", "of", "for", "to", "and", "or", "in", "on", "with", "at", "by", "from"}
NEGATION = {"without", "not", "no"}
SETTING = {"indoor", "outdoor", "marine", "underwater", "wall", "ceiling", "rv", "boat", "desktop", "handheld", "flying"}
SETTING_PHRASE = re.compile(r"\b(under water|on the water|in the air)\b", re.I)
IMPLIED = {"lightweight", "warm", "quiet", "comfortable", "comfy", "best", "cheap", "durable", "cute", "vintage", "sturdy", "gentle", "affordable"}
COLORS = {"red", "blue", "black", "white", "pink", "green", "gold", "silver", "brown", "grey", "gray", "navy", "purple", "yellow", "orange"}
MATERIALS = {"leather", "cotton", "steel", "wood", "wooden", "plastic", "brass", "wool", "silk", "rubber", "metal"}
AUDIENCE = {"men", "mens", "women", "womens", "boys", "girls", "kids", "kid", "baby", "babies", "toddler", "infant"}
SIZE = {"inch", "inches", "ft", "oz", "mm", "cm", "pack", "count", "size", "small", "medium", "large", "xl"}
EXPLICIT_SPEC = {"wireless", "waterproof", "bluetooth", "rechargeable", "cordless", "insulated"}
SYNONYMS = {
    "television", "bicycle", "refrigerator", "fridge", "handbag", "moisturizer",
    "pram", "pushchair", "couch", "earphones", "cellphone", "sneakers", "trainers",
    "sofa", "loveseat", "spectacles", "eyewear", "garbage", "rubbish",
}
BRANDS = {
    "nike", "adidas", "samsung", "apple", "sony", "dyson", "keurig", "lego", "disney",
    "honda", "ikea", "canon", "nikon", "xbox", "bosch", "dewalt", "cuisinart", "ninja",
    "kitchenaid", "logitech", "bose", "jbl", "lenovo", "asus", "tcl", "vizio", "whirlpool",
    "columbia", "patagonia", "crocs", "vans", "converse", "puma", "reebok", "yeti",
    "vitamix", "breville", "nespresso", "dove", "olay", "cerave", "maybelline", "revlon",
    "orly", "mattel", "hasbro", "graco", "chicco", "pampers", "huggies", "purina",
    "dogtra", "nordictrack", "peloton", "schwinn", "trek", "shimano", "milwaukee",
    "ryobi", "makita", "craftsman", "stanley", "moen", "kohler", "costzon", "asurion",
    "carhartt", "levi", "instant",
}
LETTERS = "abcdefghijklmnopqrstuvwxyz"
TOKEN = re.compile(r"[a-z0-9][a-z0-9.'+-]*", re.I)
CODE = re.compile(r"^(?:[a-z]{1,8}-?\d[\w-]*|\d{2,}[a-z][\w-]*|[a-z]+\d+[a-z0-9-]*)$", re.I)
HYPHEN_CODE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+){1,}", re.I)
COMPANY_TAIL = re.compile(r"\b(llc|inc|corp|co|ltd)\b", re.I)
COMPARISON = re.compile(r"\b(vs\.?|versus)\b", re.I)
QUESTION = re.compile(r"^(how|what|who|where|why|when|can|does|i)\b", re.I)
VOWELS = set("aeiou")
COMMON = {
    "nothing", "something", "because", "people", "picture", "coffee", "drone",
    "their", "there", "where", "would", "could", "about", "water", "light",
    "phone", "shoes", "shirt", "jacket", "bottle", "charger", "screen", "table",
    "chair", "house", "black", "white", "green", "small", "right", "under",
}

LANES = (
    {
        "name": "one word",
        "change": "One subject token. BM25 on that token. No vector leg, and no extra terms.",
    },
    {
        "name": "closed compound",
        "change": "Two words glued into one token. Edge n-grams on the name, lowercase at search time, so drone matches DroneHub and hub does not.",
    },
    {
        "name": "open compound",
        "change": "Two words written apart. Build the shingle before dropping stopwords so the pair stays one unit.",
    },
    {
        "name": "stemming",
        "change": "The shopper wrote a plural, a possessive, or a participle of the product word: running shoes, women's boots, roasted coffee. Fold that ending so it meets the title. These are short English titles, and past-tense verbs such as walked are not how these shoppers search. Do not stem a brand or an identifier.",
    },
    {
        "name": "misspelling",
        "change": "One token is a letter off a real word. Fuzziness stays off until this lane needs it, with a prefix of at least 3, and never on identifiers.",
    },
    {
        "name": "stopwords",
        "change": "Function words around a subject. Shingles first, then drop stopwords, so 'for' cannot outrank the subject. Do not drop without or not.",
    },
    {
        "name": "identifier",
        "change": "A model number or code. Keyword tokenizer. No stem, no fuzziness, no vector.",
    },
    {
        "name": "explicit qualifier",
        "change": "The shopper stated an attribute, a negation, or an audience. That word is a constraint, not a small boost.",
    },
    {
        "name": "implied qualifier",
        "change": "The constraint is a phrase with no facet value, such as a long flight time. A synonym or a vector leg may help this lane only.",
    },
    {
        "name": "setting",
        "change": "A medium or place that picks a different product, such as indoor, marine, or wall. The setting word is required, not a boost.",
    },
    {
        "name": "multiple subjects",
        "change": "Two heads joined by and. One head must not satisfy the query alone.",
    },
    {
        "name": "synonym",
        "change": "A paraphrase of the name on the product, such as television for TV. Do not add that synonym to the whole index until this lane moves.",
    },
    {
        "name": "company",
        "change": "A brand or company and nothing else. Exact keyword on the brand field. Stricter than a topic search. A seller intent stays exact.",
    },
    {
        "name": "company with extra words",
        "change": "A company plus a legal suffix or punctuation, such as Anno.AI LLC. Match the name with the suffix and the dots removed, and keep the raw token as a keyword. Do not let LLC or AI become the query.",
    },
    {
        "name": "natural language",
        "change": "A question or a sentence. Strip the frame before retrieval. A semantic leg can hurt this lane by matching the question shape.",
    },
    {
        "name": "comparison",
        "change": "Two sides joined by vs or versus. Do not collapse them into one bag of words.",
    },
)


def lane_by_name(name: str) -> dict:
    for lane in LANES:
        if lane["name"] == name:
            return lane
    return {"name": name, "change": ""}


@lru_cache(maxsize=1)
def _words() -> set[str]:
    path = Path("/usr/share/dict/words")
    words = {line.strip().lower() for line in path.read_text().splitlines() if line.strip()}
    words.update({
        "iphone", "ipad", "airpod", "airpods", "lego", "wifi", "tv", "ebook", "hoodie",
        "leggings", "sneakers", "bluetooth", "keurig", "nike", "adidas", "makeup", "kart",
        "women", "men", "people", "children", "something", "nothing", "hinged",
    })
    return words


@lru_cache(maxsize=1)
def _names() -> set[str]:
    path = Path("/usr/share/dict/propernames")
    if not path.exists():
        return set()
    return {line.strip().lower() for line in path.read_text().splitlines() if line.strip()}


def _tokens(query: str) -> list[str]:
    return [tok.lower().strip(".") for tok in TOKEN.findall(query or "")]


def _content(tokens: list[str]) -> list[str]:
    return [tok for tok in tokens if tok not in STOP and tok not in NEGATION]


def _edits(word: str) -> set[str]:
    splits = [(word[:i], word[i:]) for i in range(len(word) + 1)]
    deletes = [left + right[1:] for left, right in splits if right]
    transposes = [left + right[1] + right[0] + right[2:] for left, right in splits if len(right) > 1]
    replaces = [left + char + right[1:] for left, right in splits if right for char in LETTERS]
    inserts = [left + char + right for left, right in splits for char in LETTERS]
    return set(deletes + transposes + replaces + inserts)


def _inflected(token: str, words: set[str]) -> bool:
    if not token.isalpha() or len(token) < 4:
        return False
    if token.endswith("ies") and token[:-3] + "y" in words:
        return True
    if token.endswith("es") and (token[:-2] in words or token[:-1] in words):
        return True
    if token.endswith("s") and not token.endswith("ss") and token[:-1] in words:
        return True
    return False


def _affixed(token: str, words: set[str]) -> bool:
    if len(token) < 5:
        return False
    if token.endswith("ing") and token[:-3] in words:
        return True
    if token.endswith("ly") and token[:-2] in words:
        return True
    if token.endswith("ed") and (token[:-2] in words or token[:-1] in words):
        return True
    if token.endswith("er") and token[:-2] in words:
        return True
    return False


def _misspelled(token: str, words: set[str]) -> bool:
    if token in words or token in BRANDS or _stem_token(token, words, participles=True) or _affixed(token, words):
        return False
    if not token.isalpha() or not 4 <= len(token) <= 14:
        return False
    names = _names()
    for edit in _edits(token):
        if edit not in words or edit in names or len(edit) < 5 or edit[:3] != token[:3]:
            continue
        if abs(len(edit) - len(token)) > 1:
            continue
        if len(edit) == len(token):
            # Adjacent transposition only. A one-letter substitution is a different word.
            if sorted(edit) != sorted(token):
                continue
            return True
        longer, shorter = (edit, token) if len(edit) > len(token) else (token, edit)
        extra = next((char for char in longer if shorter.count(char) < longer.count(char)), "")
        if extra in VOWELS or edit in COMMON:
            return True
    return False


def _closed_compound(token: str, words: set[str]) -> bool:
    if token in words or not token.isalpha() or len(token) < 7:
        return False
    for cut in range(3, len(token) - 2):
        if token[:cut] in words and token[cut:] in words:
            return True
    return False


def _possessive(token: str, words: set[str]) -> bool:
    if not (token.endswith("'s") or token.endswith("’s")):
        return False
    stem = token[:-2]
    return bool(stem) and (
        stem in words
        or stem in {"men", "women", "kid", "baby", "child", "dog", "cat"}
        or _inflected(stem, words)
    )


def _gerund(token: str, words: set[str]) -> bool:
    if not token.isalpha() or not token.endswith("ing") or len(token) < 6:
        return False
    base = token[:-3]
    if base in words or base + "e" in words:
        return True
    return len(base) >= 3 and base[-1] == base[-2] and base[:-1] in words


def _participle(token: str, words: set[str]) -> bool:
    # A product adjective (roasted, fitted), not a past-tense verb (walked, fixed).
    if token in {"fixed", "used", "mixed", "sealed", "powered", "walked", "bought", "called"}:
        return False
    if not token.isalpha() or not token.endswith("ed") or len(token) < 5:
        return False
    if token.endswith("ied") and token[:-3] + "y" in words:
        return True
    if token[:-1] in words or token[:-2] in words:
        return True
    return len(token) >= 6 and token[-3] == token[-4] and token[:-3] in words


def _stem_token(token: str, words: set[str], *, participles: bool) -> bool:
    if _possessive(token, words) or _inflected(token, words) or _gerund(token, words):
        return True
    return participles and _participle(token, words)


def _identifier(query: str, tokens: list[str]) -> bool:
    if HYPHEN_CODE.search(query) and any(char.isdigit() for char in query):
        return True
    for token in tokens:
        if re.fullmatch(r"\d+x\d+", token) or re.fullmatch(r"\d+(?:ml|mls|oz|mm|cm|ft|in|pk|st|nd|rd|th)", token):
            continue
        if CODE.match(token) and any(char.isdigit() for char in token) and not token.isdigit():
            return True
        if token.isdigit() and len(token) >= 4 and not token.startswith(("19", "20")):
            return True
    lines = {"iphone", "ipad", "ipod", "galaxy", "pixel", "kindle", "xbox"}
    for left, right in zip(tokens, tokens[1:]):
        if left in lines and right.isdigit():
            return True
    return False


def classify_query(query: str) -> dict:
    """Return the one lane this query belongs in, and the change allowed to move it."""
    text = (query or "").strip()
    tokens = _tokens(text)
    words = _words()
    content = _content(tokens)
    empty = {"query": text, "category": "", "change": "No tokens to classify."}
    if not tokens:
        return empty

    def pack(name: str) -> dict:
        lane = lane_by_name(name)
        return {"query": text, "category": lane["name"], "change": lane["change"]}

    if COMPARISON.search(text):
        return pack("comparison")
    dotted = re.search(r"\b[a-z]{2,}\.[a-z]{2,}\b", text, re.I)
    if (COMPANY_TAIL.search(text) and len(tokens) <= 6) or (dotted and len(tokens) <= 4):
        return pack("company with extra words")
    if _identifier(text, tokens):
        return pack("identifier")
    if "?" in text or QUESTION.match(text) or len(tokens) >= 12:
        return pack("natural language")
    if any(_misspelled(tok, words) for tok in content):
        return pack("misspelling")
    match = re.search(r"\b([a-z]{4,})\s+and\s+([a-z]{4,})\b", text, re.I)
    if match:
        left, right = match.group(1).lower(), match.group(2).lower()
        skip = IMPLIED | COLORS | {"long", "make", "with", "your", "this"}
        if left not in skip and right not in skip and (_inflected(left, words) or left in words) and (_inflected(right, words) or right in words):
            return pack("multiple subjects")
    if any(tok in SYNONYMS for tok in content):
        return pack("synonym")
    if len(tokens) == 1 and tokens[0] in BRANDS:
        return pack("company")
    if len(content) == 1 and _stem_token(content[0], words, participles=False):
        return pack("stemming")
    if len(content) == 1 and _closed_compound(content[0], words):
        return pack("closed compound")
    if len(content) == 1 and content[0].isalpha() and content[0] in words and len(tokens) == 1:
        return pack("one word")
    if any(tok in SETTING for tok in content) or SETTING_PHRASE.search(text):
        return pack("setting")
    if any(tok in IMPLIED for tok in content) or re.search(r"\blong (flight|battery|lasting|range|runtime)\b", text, re.I):
        return pack("implied qualifier")
    stem_block = BRANDS | NEGATION | COLORS | MATERIALS | AUDIENCE | SIZE | EXPLICIT_SPEC | IMPLIED | SETTING
    if 2 <= len(content) <= 4 and any(_stem_token(tok, words, participles=True) for tok in content):
        if not any(tok in stem_block for tok in content):
            return pack("stemming")
    hard = NEGATION | COLORS | MATERIALS | AUDIENCE | SIZE | EXPLICIT_SPEC
    if any(tok in hard for tok in tokens) or len(content) >= 3:
        return pack("explicit qualifier")
    if any(tok in STOP for tok in tokens) and content:
        return pack("stopwords")
    if len(content) == 1 and content[0].isalpha() and content[0] in words:
        return pack("one word")
    if len(content) == 2 and all(tok.isalpha() for tok in content):
        return pack("open compound")
    return pack("explicit qualifier")

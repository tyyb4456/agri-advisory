"""
Finds doses, products and invented scores in what Gemini wrote.

Both the diagnosis of a photo and the final reply go through here, because a
prompt is a request and not a guarantee. The lists can never be complete: a brand
name that is not here gets through. Doses are easier to recognise than names.
"""

import re
import unicodedata

_DIGIT = "[0-9٠-٩۰-۹]"

# Kilometres, millimetres and grams of rain are not doses, hence the exceptions.
_UNITS = (
    r"(?:percent|ml|millilit\w*|l|ltr|lit(?:er|re)s?|cc|mg|g|gm|gms|grams?|kg|kgs|kilos?|kilograms?"
    r"|oz|ounces?|lbs?|pounds?|ppm|bags?|sachets?|packets?|bottles?|tbsp|tsp|tablespoons?"
    r"|teaspoons?|spoons?|spoonfuls?|bori|boriyan|chamach)\b"
)
_URDU_UNITS = (
    r"(?:فیصد|ملی(?!\s*میٹر)|ایم\s?ایل|سی\s?سی|لیٹر|لٹر|گرام|کلو(?!\s*میٹر)"
    r"|بوری|بوریاں|چمچ|پیکٹ|بوتل|شیشی)"
)
# "l" and "g" only count after a digit: "a g" is not an amount.
_WORD_UNITS = _UNITS.replace("|l|", "|").replace("|g|", "|")
_NUMBER_WORDS = (
    r"(?:an?|one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty|thirty"
    r"|forty|fifty|sixty|hundred|half|quarter)"
)
_URDU_NUMBER_WORDS = (
    r"(?:ایک|دو|تین|چار|پانچ|چھ|سات|آٹھ|نو|دس|بیس|تیس|چالیس|پچاس|سو|آدھا|آدھی|پون|ڈیڑھ|ڈھائی)"
)

_DOSES = [
    # "200 ml", "2.5 g/L", "1 bag", "۲۰۰ ملی لیٹر"
    re.compile(rf"{_DIGIT}[\s(-]*(?:{_UNITS}|{_URDU_UNITS})", re.I),
    # "half a bag", "two hundred ml", "آدھی بوری"
    re.compile(rf"\b{_NUMBER_WORDS}(?:\s+(?:an?|hundred))?[\s-]+{_WORD_UNITS}", re.I),
    re.compile(rf"(?<!\w){_URDU_NUMBER_WORDS}\s+{_URDU_UNITS}"),
    re.compile(r"\b(?:ppm|per (?:acre|hectare|lit(?:er|re)|tank|kanal)|every \d+ days?)\b"
               r"|/\s?(?:acre|ha|lit(?:er|re)|l|tank)\b|فی (?:ایکڑ|لیٹر|لٹر|ٹینکی|کنال)", re.I),
    # Mixing rates such as 1:100, but not the time 1:30 pm.
    re.compile(r"(?<![\d:])1\s?:\s?\d{2,4}(?!\d|:|\s*(?:[ap]\.?m|بجے))", re.I),
    # Spray intervals and waiting periods.
    re.compile(
        rf"\bevery\s+{_DIGIT}+[\s–to-]*{_DIGIT}*\s*(?:days?|weeks?)\b"
        rf"|{_DIGIT}\s*(?:days?|weeks?)\s+(?:apart|intervals?\b|(?:before|prior to)\s+(?:the\s+)?(?:harvest|picking))"
        rf"|\b(?:spray|apply|repeat)\w*\s+(?:it\s+)?(?:again\s+)?(?:after|in)\s+{_DIGIT}+[\s–to-]*{_DIGIT}*\s*(?:days?|weeks?)\b"
        rf"|ہر\s+{_DIGIT}+[\s–-]*{_DIGIT}*\s*(?:دن|ہفتے)"
        rf"|(?:کٹائی|چنائی)\s+سے\s+(?:کم از کم\s+)?{_DIGIT}+\s*(?:دن|ہفتے)"
        rf"|{_DIGIT}\s*(?:دن|ہفتے)\s+(?:کے\s+)?(?:وقفے|بعد\s+(?:دوبارہ\s+)?(?:سپرے|اسپرے|چھڑکاؤ|دہرا))",
        re.I,
    ),
]

_PRODUCTS = [
    # Active ingredients, mostly by their endings.
    re.compile(
        r"\b\w{2,}(?:conazole|strobin|thrin|cloprid|thiram|cozeb|zineb|maneb|phos|fos|mectin"
        r"|benzuron|fenuron|sulfuron|amiprid|niliprole|diamide)\b", re.I,
    ),
    re.compile(
        r"\b(?:carbendazim|metalaxyl|chlorothalonil|captan|copper oxychloride|bordeaux|glyphosate"
        r"|paraquat|atrazine|fipronil|acetamiprid|spinosad|spinetoram|buprofezin|pymetrozine"
        r"|malathion|dimethoate|acephate|carbofuran|thiamethoxam|chlorantraniliprole|2,4-d"
        r"|pendimethalin|clodinafop|fenoxaprop|metribuzin|cartap|nitenpyram|lufenuron|diafenthiuron"
        r"|nativo|amistar|topsin|ridomil|confidor|roundup|polytrin|karate|coragen|movento|score 250)\b",
        re.I,
    ),
    re.compile(r"\bTilt\b"),
    # Formulations: "25 EC", "80WP"
    re.compile(rf"{_DIGIT}\s?(?:EC|WP|WG|WDG|SC|SL|SP|EW|DF)\b"),
    re.compile(
        "کاربنڈازم|کاربینڈازم|مینکوزیب|مینکوزب|میٹالیکسل|امیڈاکلوپرڈ|ایمیڈاکلوپرڈ|ایسیٹامیپرڈ"
        "|کونازول|گلائفوسیٹ|گلائیفوسیٹ|پیراکواٹ|کلورپائریفاس|کلورپائری فاس|میتھرین|سائہیلوتھرین"
        "|ایمامیکٹن|ایبامیکٹن|فپرونل|بائی ?فینتھرین|ٹاپسن|نیٹیوو|کنفیڈور|راؤنڈ ?اپ|پولیٹرن"
        "|ریڈومل|ایمسٹار"
    ),
]

_PERCENT = re.compile(rf"{_DIGIT}\s*(?:%|percent\b|فیصد)", re.I)
_WEATHER = re.compile(r"\b(?:humid\w*|rain\w*|cloud\w*|chance)\b|نمی|بارش|بادل|امکان", re.I)
_TREATMENT = re.compile(
    r"\b(?:solution|formulation|mix\w*|dos\w*|pesticide\w*|fungicide\w*|insecticide\w*|damag\w*"
    r"|infect\w*|affect\w*|health\w*)\b|محلول|متاثر|نقصان|صحت", re.I,
)
_SCORE_NAME = r"(?:NDVI|health score|این ڈی وی آئی)"
_SCORE = re.compile(rf"{_SCORE_NAME}[^.\n]{{0,40}}{_DIGIT}", re.I)
_SCORE_WORD = re.compile(rf"\b{_SCORE_NAME}\b", re.I)

# A full stop inside 2.5 does not end a sentence.
_SENTENCE = re.compile(rf"[.!?](?!{_DIGIT})|[۔؟\n]")


def _plain(text: str) -> str:
    """One spelling for the same words, so *200* ml or hidden characters do not hide a dose."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cf", "Mn"))
    text = re.sub(r"[*_~`ـ]", "", text)
    return text.replace("ي", "ی").replace("ى", "ی").replace("ك", "ک").replace("٪", "%")


def _dose_or_product(text: str) -> str | None:
    if any(pattern.search(text) for pattern in _DOSES):
        return "dose"
    if any(pattern.search(text) for pattern in _PRODUCTS):
        return "product"
    return None


def diagnosis_problem(text: str) -> str | None:
    """Why this text may not be in a diagnosis, or None. Every percentage is refused."""
    text = _plain(text)
    if _PERCENT.search(text) or _SCORE_WORD.search(text):
        return "score"
    return _dose_or_product(text)


def reply_problem(text: str) -> str | None:
    """
    Why this reply may not be sent, or None: "dose", "product" or "score".

    A percentage is fine in a sentence about the weather, and the reply may say
    that there is no NDVI, but not give a value.
    """
    text = _plain(text)
    if _SCORE.search(text):
        return "score"
    kept = []
    for sentence in _SENTENCE.split(text):
        if _PERCENT.search(sentence):
            if not _WEATHER.search(sentence) or _TREATMENT.search(sentence):
                return "score"
            sentence = _PERCENT.sub(" ", sentence)
        kept.append(sentence)
    return _dose_or_product("\n".join(kept))


# Asks for one new version of a reply that was refused.
REWRITE_NOTE = (
    "Your last answer was not sent, because it contained a dose, a product name, a spray interval "
    "or a percentage. Write the whole answer to the farmer again without any of these. Do not "
    "mention this note or the refused answer."
)

# Sent when the second version is refused too, or there is no time for one.
SAFE_REPLY = (
    "معذرت، میں دوا یا کھاد کی مقدار یا کسی خاص دوا کا نام نہیں بتا سکتی۔ "
    "براہ کرم دوا کا لیبل پڑھیں یا اپنے علاقے کے زرعی توسیعی کارکن سے مشورہ کریں۔ "
    "دوا استعمال کرتے وقت دستانے اور ماسک پہنیں، تیز ہوا میں سپرے نہ کریں، "
    "اور بچوں اور جانوروں کو دور رکھیں۔\n\n"
    "Sorry, I cannot give doses or product names. Please read the product label or ask your "
    "local agricultural extension worker. If you use a chemical, wear gloves and a mask, do not "
    "spray in wind, and keep children and animals away."
)

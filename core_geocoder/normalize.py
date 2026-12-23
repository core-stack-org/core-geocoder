"""Text normalization, Indian place-name phonetic folding, and canonical aliases."""

from __future__ import annotations

import re
import unicodedata

# Parenthetical suffixes common in Census 2011 / BharatMaps / SOI layers
_PAREN_RE = re.compile(r"\(([^)]*)\)")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_MULTI_SPACE_RE = re.compile(r"\s+")

# Tokens indicating non-village features in GeoJSON layers
_URBAN_PAREN_MARKERS = {
    "m corp",
    "m corp.",
    "m",
    "m cl",
    "mci",
    "np",
    "ct",
    "og",
    "nac",
    "cb",
    "tp",
    "cmc",
    "tmc",
    "nt",
    "its",
    "mb",
    "m.corp",
}
_NON_VILLAGE_NAME_MARKERS = (
    "reserved forest",
    "reserve forest",
    "protected forest",
    "unclassed forest",
    "river ",
    " river",
    "forest block",
    "uninhabited forest",
)

# Role-specific administrative noise words stripped from user queries / names
_NOISE_PATTERNS: dict[str, re.Pattern[str]] = {
    "state": re.compile(r"\b(state|ut|union territory|nct of|the)\b"),
    "district": re.compile(r"\b(district|distt|dist|zilla|zila|jila)\b"),
    "tehsil": re.compile(
        r"\b(tehsil|tahsil|tahasil|taluk|taluka|talq|block|cd block|c d block|"
        r"mandal|circle|subdistrict|sub district|subdivision|sub division|"
        r"anchal|panchayat samiti|janpad|hobli|firka|revenue circle)\b"
    ),
    "panchayat": re.compile(r"\b(gram panchayat|grama panchayat|grampanchayat|panchayat|gp|g p)\b"),
    "village": re.compile(r"\b(village|vill|vil|gram|grama|gaon|mouza|mauza|revenue village|rv)\b"),
    "generic": re.compile(r"\b(the)\b"),
}

# Canonical state aliases -> normalized SOI state_name
STATE_ALIASES: dict[str, list[str]] = {
    "andaman and nicobar": [
        "andaman and nicobar islands",
        "andaman nicobar",
        "andaman nicobar islands",
        "a and n islands",
        "an",
    ],
    "andhra pradesh": ["ap", "andhra"],
    "arunachal pradesh": ["ar", "arunachal"],
    "assam": ["as"],
    "bihar": ["br"],
    "chandigarh": ["ch"],
    "chhattisgarh": ["cg", "chhatisgarh", "chattisgarh", "chhattishgarh"],
    "dadra and nagar haveli and daman and diu": [
        "the dadra and nagar haveli and daman and diu",
        "dadra nagar haveli daman diu",
        "dadra and nagar haveli",
        "daman and diu",
        "dnhdd",
        "dn",
        "dd",
    ],
    "delhi": ["dl", "new delhi", "nct of delhi", "nct delhi"],
    "goa": ["ga"],
    "gujarat": ["gj", "gujrat"],
    "haryana": ["hr"],
    "himachal pradesh": ["hp", "himachal"],
    "jammu and kashmir": ["jk", "j and k", "jammu kashmir"],
    "jharkhand": ["jh"],
    "karnataka": ["ka", "kar"],
    "kerala": ["kl"],
    "ladakh": ["la"],
    "lakshadweep": ["ld"],
    "madhya pradesh": ["mp"],
    "maharashtra": ["mh", "maharastra"],
    "manipur": ["mn"],
    "meghalaya": ["ml"],
    "mizoram": ["mz"],
    "nagaland": ["nl"],
    "odisha": ["or", "od", "orissa"],
    "puducherry": ["py", "pondicherry", "pondy"],
    "punjab": ["pb"],
    "rajasthan": ["rj", "raj"],
    "sikkim": ["sk"],
    "tamil nadu": ["tn", "tamilnadu"],
    "telangana": ["ts", "tg", "telengana"],
    "tripura": ["tr"],
    "uttar pradesh": ["up"],
    "uttarakhand": ["uk", "uttaranchal", "uttrakhand"],
    "west bengal": ["wb", "bengal"],
}

# Bidirectional historical / spelling synonym groups for Indian districts.
# Any member resolves to any other member present in SOI.
DISTRICT_SYNONYM_GROUPS: list[tuple[str, ...]] = [
    ("allahabad", "prayagraj"),
    ("faizabad", "ayodhya"),
    ("sant ravidas nagar", "bhadohi", "sant ravidas nagar bhadohi"),
    ("jyotiba phule nagar", "amroha"),
    ("mahamaya nagar", "hathras"),
    ("kanshiram nagar", "kasganj"),
    ("prabuddha nagar", "shamli"),
    ("panchsheel nagar", "hapur"),
    ("bhim nagar", "sambhal"),
    ("csm nagar", "amethi", "chatrapati shahuji maharaj nagar"),
    ("bangalore", "bengaluru", "bangalore urban", "bengaluru urban"),
    ("bangalore rural", "bengaluru rural"),
    ("mysore", "mysuru"),
    ("belgaum", "belagavi"),
    ("gulbarga", "kalaburagi"),
    ("bijapur", "vijayapura", "vijayapur"),
    ("bellary", "ballari"),
    ("shimoga", "shivamogga"),
    ("tumkur", "tumakuru"),
    ("chikmagalur", "chikkamagaluru"),
    ("chikballapur", "chikkaballapur", "chikkaballapura", "chik ballapur"),
    ("mangalore", "dakshina kannada"),
    ("hubli", "dharwad"),
    ("gurgaon", "gurugram"),
    ("mewat", "nuh"),
    ("hoshangabad", "narmadapuram"),
    ("aurangabad", "chhatrapati sambhajinagar", "sambhajinagar"),
    ("osmanabad", "dharashiv"),
    ("ahmednagar", "ahilyanagar", "ahmadnagar"),
    ("pune", "poona"),
    ("mumbai", "bombay"),
    ("vadodara", "baroda"),
    ("bharuch", "broach"),
    ("kachchh", "kutch", "kutchh"),
    ("panch mahals", "panchmahal", "panchmahals"),
    ("sabar kantha", "sabarkantha"),
    ("banas kantha", "banaskantha"),
    ("dohad", "dahod"),
    ("ahmedabad", "ahmadabad"),
    ("mehsana", "mahesana"),
    ("baleshwar", "balasore"),
    ("kendujhar", "keonjhar"),
    ("nabarangpur", "nabarangapur", "nawarangpur"),
    ("subarnapur", "sonepur", "sonapur"),
    ("anugul", "angul"),
    ("baudh", "boudh"),
    ("debagarh", "deogarh"),
    ("jagatsinghapur", "jagatsinghpur"),
    ("jajapur", "jajpur"),
    ("kandhamal", "phulbani"),
    ("khordha", "khurda"),
    ("bardhaman", "burdwan", "purba bardhaman", "paschim bardhaman"),
    ("medinipur", "midnapore"),
    ("purba medinipur", "east midnapore"),
    ("paschim medinipur", "west midnapore"),
    ("hugli", "hooghly"),
    ("haora", "howrah"),
    ("koch bihar", "cooch behar", "coochbehar"),
    ("darjiling", "darjeeling"),
    ("maldah", "malda"),
    ("puruliya", "purulia"),
    ("north twenty four parganas", "north 24 parganas", "24 parganas north"),
    ("south twenty four parganas", "south 24 parganas", "24 parganas south"),
    ("ysr", "kadapa", "cuddapah", "ysr kadapa"),
    ("sri potti sriramulu nellore", "nellore", "spsr nellore"),
    ("visakhapatnam", "vizag", "vishakhapatnam"),
    ("ananthapur", "anantapur", "anantapuramu"),
    ("thrissur", "trichur", "trissur"),
    ("kollam", "quilon"),
    ("alappuzha", "alleppey"),
    ("kozhikode", "calicut"),
    ("kannur", "cannanore"),
    ("palakkad", "palghat"),
    ("thiruvananthapuram", "trivandrum"),
    ("pathanamthitta", "pattanamthitta"),
    ("tiruchirappalli", "trichy", "tiruchirapalli"),
    ("thoothukkudi", "tuticorin", "thoothukudi"),
    ("kancheepuram", "kanchipuram"),
    ("tirunelveli", "tinnevelly"),
    ("villupuram", "viluppuram"),
    ("tiruvallur", "thiruvallur"),
    ("thiruvarur", "tiruvarur"),
    ("puducherry", "pondicherry"),
    ("kaimur", "kaimur bhabua", "bhabua"),
    ("purbi champaran", "east champaran", "purba champaran"),
    ("pashchim champaran", "west champaran", "paschim champaran"),
    ("janjgir champa", "janjgir-champa"),
    ("dakshin bastar dantewada", "dantewada"),
    ("uttar bastar kanker", "kanker"),
    ("kabeerdham", "kabirdham", "kawardha"),
    ("saraikela kharsawan", "seraikela kharsawan", "saraikela-kharsawan"),
    ("purbi singhbhum", "east singhbhum"),
    ("pashchimi singhbhum", "west singhbhum"),
    ("sahibganj", "sahebganj"),
    ("kodarma", "koderma"),
    ("dholpur", "dhaulpur"),
    ("jalore", "jalor"),
    ("jhunjhunu", "jhunjhunun"),
    ("chittorgarh", "chittaurgarh"),
    ("firozpur", "ferozepur", "ferozpur"),
    ("sas nagar", "mohali", "sahibzada ajit singh nagar"),
    ("sbs nagar", "nawanshahr", "shahid bhagat singh nagar"),
    ("sri muktsar sahib", "muktsar"),
    ("hisar", "hissar"),
    ("sonipat", "sonepat"),
    ("yamunanagar", "yamuna nagar"),
    ("kullu", "kulu"),
    ("lahaul and spiti", "lahul and spiti"),
    ("udham singh nagar", "udam singh nagar"),
    ("pauri garhwal", "garhwal"),
    ("dehradun", "dehra dun"),
    ("hardwar", "haridwar"),
    ("baramula", "baramulla"),
    ("badgam", "budgam"),
    ("shupiyan", "shopian"),
    ("bandipore", "bandipora"),
    ("rajauri", "rajouri"),
    ("leh", "leh ladakh"),
    ("sibsagar", "sivasagar"),
    ("morigaon", "marigaon"),
    ("dima hasao", "north cachar hills"),
    ("kamrup metropolitan", "kamrup metro"),
]

# Precomputed lookup: alias_norm -> list of sibling norms
DISTRICT_SYNONYM_MAP: dict[str, set[str]] = {}
for _grp in DISTRICT_SYNONYM_GROUPS:
    _s = set(_grp)
    for _item in _grp:
        DISTRICT_SYNONYM_MAP.setdefault(_item, set()).update(_s)


def strip_accents(text: str) -> str:
    """Fold Unicode characters with diacritics to plain ASCII equivalents."""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def classify_village_feature(name: str, census_code: str | None = None) -> str:
    """Classify a polygon/record from village layers as village, urban_town, or non_village."""
    raw = (name or "").strip()
    lower = raw.lower()
    if not lower:
        return "non_village"

    if lower in {"forest", "river", "waterbody", "water body", "lake", "sea", "hills", "hill"}:
        return "non_village"
    for marker in _NON_VILLAGE_NAME_MARKERS:
        if marker in lower:
            return "non_village"

    for paren in _PAREN_RE.findall(lower):
        token = paren.strip().strip(".")
        if token in _URBAN_PAREN_MARKERS or token.startswith("m corp"):
            return "urban_town"

    if census_code and census_code.isdigit() and int(census_code) >= 800000:
        return "urban_town"

    return "village"


def normalize_name(text: str | None, role: str = "generic", strip_parens: bool = True) -> str:
    """Normalize an Indian administrative name for indexing and matching."""
    if not text:
        return ""
    s = strip_accents(str(text)).lower().strip()
    if strip_parens:
        s = _PAREN_RE.sub(" ", s)
    s = s.replace("&", " and ")
    s = s.replace("/", " ")
    s = s.replace("-", " ")
    s = s.replace("_", " ")
    s = _NON_ALNUM_RE.sub(" ", s)
    s = _MULTI_SPACE_RE.sub(" ", s).strip()

    pattern = _NOISE_PATTERNS.get(role)
    if pattern is not None:
        cleaned = pattern.sub(" ", s)
        cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
        # Keep original if stripping noise words empties the string (e.g. "Panchayat" alone)
        if cleaned:
            s = cleaned

    return s


def phonetic_key(norm_text: str) -> str:
    """Compute a lightweight Indian-English transliteration fold key.

    Designed to bridge common Romanization variations like:
    - Chikkaballapura / Chikballapur
    - Medinipur / Midnapore
    - Phulbani / Fulbani
    - Khandwa / Khandva
    - Baleshwar / Baleswar
    """
    if not norm_text:
        return ""
    tokens = norm_text.split()
    out_tokens: list[str] = []
    for tok in tokens:
        t = tok
        # Common digraph normalizations
        t = t.replace("chh", "ch")
        t = t.replace("sh", "s")
        t = t.replace("ph", "f")
        t = t.replace("gh", "g")
        t = t.replace("kh", "k")
        t = t.replace("bh", "b")
        t = t.replace("dh", "d")
        t = t.replace("th", "t")
        t = t.replace("jh", "j")
        t = t.replace("aa", "a")
        t = t.replace("ee", "i")
        t = t.replace("oo", "u")
        t = t.replace("ou", "u")
        t = t.replace("au", "o")
        t = t.replace("v", "w")
        t = t.replace("z", "j")
        t = t.replace("q", "k")
        # Normalize non-initial y -> i
        if len(t) > 1:
            t = t[0] + t[1:].replace("y", "i")
        # Collapse consecutive identical characters
        collapsed: list[str] = []
        for ch in t:
            if not collapsed or collapsed[-1] != ch:
                collapsed.append(ch)
        t = "".join(collapsed)
        # Drop trailing 'a' on longer words (pura/pur, nagara/nagar, ballapura/ballapur)
        if len(t) >= 5 and t.endswith("a"):
            t = t[:-1]
        out_tokens.append(t)
    return " ".join(out_tokens)


def canonicalize_state_norm(raw_state: str | None) -> str:
    """Return canonical normalized state name if known via STATE_ALIASES, else normalized input."""
    norm = normalize_name(raw_state, role="state")
    if not norm:
        return ""
    if norm in STATE_ALIASES:
        return norm
    for canonical, aliases in STATE_ALIASES.items():
        if norm in aliases:
            return canonical
    return norm

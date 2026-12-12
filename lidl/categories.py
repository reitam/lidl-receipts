"""Food / Non Food besorolás a nyugtatételekhez.

A nyugtákon a terméknevek rövidítettek, ezért a besorolás kulcsszavas és
hozzávetőleges. A műszaki cikkeket a garancia-modul ismeri fel; a háztartási,
kozmetikai, textil-, konyhai, barkács- és játék jellegű tételeket kulcsszavak
alapján soroljuk a Non Food kategóriába. Minden más tétel Food.
"""

from __future__ import annotations

import re
import unicodedata

from .warranty import classify_item

FOOD = "Food"
NON_FOOD = "Non Food"

# Egyértelmű, nem élelmiszer jellegű kulcsszavak (ékezet nélkül, kisbetűvel).
_NON_FOOD_SUBSTRINGS = (
    # tisztítás, háztartás
    "mososzer",
    "oblito",
    "mosogato",
    "tisztito",
    "fertotlenito",
    "suro",
    "hypo",
    "domestos",
    "szivacs",
    "kefe",
    "sepro",
    "felmoso",
    "rongy",
    "szemeteszsak",
    "alufolia",
    "folpack",
    "sutopapir",
    "papirtorlo",
    "wc-papir",
    "wc papir",
    "szalveta",
    "papirzsebkendo",
    "torlokendo",
    "nedves torlo",
    "pelenka",
    "betet",
    "fultisztito",
    "pamut",
    "gyertya",
    "elem",
    "izzo",
    "lampa",
    "hosszabbito",
    "kabel",
    "fejhallgato",
    "usb",
    "akkumulator",
    "akku",
    # kozmetika, higiénia
    "sampon",
    "balzsam",
    "tusfurdo",
    "szappan",
    "fogkrem",
    "fogkefe",
    "szajviz",
    "dezodor",
    "borotva",
    "borotvahab",
    "testapolo",
    "kezkrem",
    "arckrem",
    "napozo",
    "smink",
    "kormos",
    "parfum",
    "hajlakk",
    "hajgumi",
    "fesu",
    # textil, ruházat
    "zokni",
    "polo",
    "nadrag",
    "alsonemu",
    "torolkozo",
    "agynemu",
    "takaro",
    "szonyeg",
    "fuggony",
    # konyha, edény
    "edeny",
    "serpeny",
    "fazek",
    "tanyer",
    "pohar",
    "evoeszk",
    "vagodeszka",
    "sutoforma",
    "tarolo",
    # barkács, kert
    "csavar",
    "szog",
    "csavarhuz",
    "kalapacs",
    "furesz",
    "csiszolo",
    "festek",
    "ecset",
    "ragaszto",
    "meroszalag",
    "viragfold",
    "kaspo",
    "locsolo",
    "slag",
    "virag",
    "vedoszemuveg",
    # iroda, játék
    "ceruza",
    "filc",
    "fuze",
    "mappa",
    "vonalzo",
    "szamologep",
    "jatek",
    "kirako",
    "pluss",
    "lego",
    "puzzle",
    "tarsas",
    "konyv",
    "ujsag",
    "magazin",
    "dvd",
    # egyéb
    "cigaretta",
    "dohany",
    "kutya",
    "macska",
    "kutyatap",
    "macskatap",
    "allateledel",
    "visszav.dij",
    "konyhai tkendo",
    "tkendo",
)

# Rövid, többjelentésű szavak: csak önálló szóként számítanak.
_NON_FOOD_PATTERNS = (
    re.compile(r"\btolto\b"),  # töltő, nem a „töltött” étel
    re.compile(r"\bkes\b"),  # kés, nem a „kesudió”
    re.compile(r"\bvilla\b"),  # villa, nem a „villányi” bor
)

_SPECIAL_RAW = (
    ("cipő", NON_FOOD),  # cipő, de a „cipó” (kenyér) Food marad
)


def _norm(text: object) -> str:
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return text.lower()


def classify_food(
    name: str,
    article_id: str = "",
    catalog: dict | None = None,
) -> str:
    """Food vagy Non Food kategória egy nyugtatétel neve alapján.

    Ha van jóváhagyott (vagy még jóváhagyásra váró, provizórikus) katalógus-
    bejegyzés a cikkszámhoz, az elsőbbséget élvez a kulcsszavas besorolással
    szemben.
    """
    article_id = str(article_id or "")
    if article_id and catalog:
        entry = catalog.get("articles", {}).get(article_id)
        if isinstance(entry, dict) and entry.get("status") in ("approved", "pending"):
            food = entry.get("food")
            if food in (FOOD, NON_FOOD):
                return food

    raw = str(name or "").lower()
    for marker, category in _SPECIAL_RAW:
        if marker in raw:
            return category

    # A garancia-modul által ismert műszaki cikkek biztosan Non Food.
    if classify_item(name) is not None:
        return NON_FOOD

    normalized = _norm(name)
    if any(keyword in normalized for keyword in _NON_FOOD_SUBSTRINGS):
        return NON_FOOD
    if any(pattern.search(normalized) for pattern in _NON_FOOD_PATTERNS):
        return NON_FOOD
    return FOOD

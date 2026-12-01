"""Hebrew rendering of machine-generated reasons.

Signals and collectors record why a value is missing in English, because code
and logs are English. The digest and the dashboard are read in Hebrew and get
shared onward, so the translation happens at render time rather than being
baked into the signal itself.

An unmapped reason falls through in English: a slightly foreign sentence is far
better than a lost explanation.
"""

from __future__ import annotations

import re

PATTERNS: list[tuple[str, str]] = [
    # Availability / history
    (r"^inputs present but none has enough history for a percentile$",
     "הקלטים קיימים אך לאף אחד אין עדיין מספיק היסטוריה לחישוב אחוזון"),
    (r"^no availability input reported for this SKU$",
     "אף מקור זמינות לא דיווח על שבב זה"),
    (r"^INSUFFICIENT_HISTORY$", "אין עדיין מספיק היסטוריה"),
    (r"^no reading older than (\d+) days$", r"אין קריאה ישנה מ-\1 ימים"),
    (r"^no recent reading$", "אין קריאה עדכנית"),
    (r"^direction could not be established$", "לא ניתן לקבוע כיוון"),
    (r"^prior value was zero$", "הערך הקודם היה אפס"),
    (r"^signal (.+) has never been computed$", r"הסיגנל \1 מעולם לא חושב"),
    (r"^no value$", "אין ערך"),

    # Prices
    (r"^needs both an on-demand and a ([0-9+-]+) day committed price from Together$",
     r"נדרשים גם מחיר מיידי וגם מחיר מחויבות ל-\1 יום מ-Together"),
    (r"^inputs present but none has moved recently$",
     "יש קלטים, אבל אף אחד מהם לא זז לאחרונה"),
    (r"^network did not come up within 90s.*$", "הרשת לא עלתה תוך 90 שניות"),
    (r"^needs a current median price for both ([A-Z0-9]+) and ([A-Z0-9]+)$",
     r"נדרש מחיר חציוני עדכני גם ל-\1 וגם ל-\2"),
    (r"^no ([A-Z0-9]+) price history stored$", r"לא נשמרה היסטוריית מחירים ל-\1"),
    (r"^page parsed but no prices matched$", "העמוד נקרא אך אף מחיר לא הותאם"),

    # Tokens
    (r"^no token volume collected$", "לא נאסף נפח טוקנים"),
    (r"^needs both per-model prices and per-model volume$",
     "נדרשים גם מחירים לכל מודל וגם נפח לכל מודל"),
    (r"^no day had both volume and a matching price$",
     "לא נמצא יום עם נפח ומחיר תואם"),
    (r"^volume change is driven by one model — a mix shift, not a demand change$",
     "שינוי הנפח נובע ממודל בודד — הסטת תמהיל ולא שינוי בביקוש"),
    (r"^rankings endpoint returned no usable volume$",
     "נקודת הקצה של הדירוגים לא החזירה נפח שמיש"),

    # Residual
    (r"^no residual observation newer than (\d+) days -- add one to (.+)$",
     r"אין תצפית ערך שיורי חדשה מ-\1 ימים — יש להוסיף אחת ל-\2"),
    (r"^no manual residual observations file$", "אין קובץ תצפיות ערך שיורי ידניות"),
    (r"^entries present but missing original cost or age$",
     "קיימות רשומות אך חסרים מחיר מקורי או גיל"),

    # Market
    (r"^needs (\d+) sessions for the basket and NVDA$",
     r"נדרשים \1 ימי מסחר עבור הסל ועבור NVDA"),
    (r"^no price history returned$", "לא הוחזרה היסטוריית מחירים"),
    (r"^no ticker returned data$", "אף טיקר לא החזיר נתונים"),

    # Collectors
    (r"^SILICONDATA_API_KEY not set; free GPU price series stand in, and rolling "
     r"signals wait for their own history$",
     "מפתח Silicon Data לא הוגדר; סדרות המחיר החינמיות משמשות תחליף, "
     "והסיגנלים המתגלגלים ממתינים להיסטוריה משלהם"),
    (r"^disabled in config$", "מנוטרל בהגדרות"),
    (r"^yfinance is not installed$", "החבילה yfinance אינה מותקנת"),
    (r"^collector returned nothing$", "האוסף לא החזיר דבר"),
    (r"^(\d+) of (\d+) readings failed$", r"\1 מתוך \2 קריאות נכשלו"),
    (r"^no GPU provider returned prices \((\d+) attempted\)$",
     r"אף ספק GPU לא החזיר מחירים (\1 נוסו)"),
]

_COMPILED = [(re.compile(p), r) for p, r in PATTERNS]


def reason(text: str | None) -> str:
    """Translate a machine reason to Hebrew, or return it unchanged."""
    if not text:
        return ""
    value = str(text).strip()
    for pattern, replacement in _COMPILED:
        translated, count = pattern.subn(replacement, value)
        if count:
            return translated
    return value

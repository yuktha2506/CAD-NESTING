import re
from pathlib import PurePosixPath


HARDWARE_REASON = "Purchased fastener is excluded from flat-sheet nesting."
HOSE_REASON = "Hose or hose clamp is excluded from flat-sheet nesting."
BOSS_REASON = "A raised or welded boss is excluded from flat-sheet nesting."
MANUAL_REASON = "Excluded from flat-sheet nesting by drawing review."
REASONS = (HARDWARE_REASON, HOSE_REASON, BOSS_REASON, MANUAL_REASON)

HOSE_CLAMP = re.compile(r"\bHOSE CLAMP\b")
HOSE = re.compile(r"\b(?:RUBBER(?: GAS)?|PU|POLYURETHANE) HOSE\b")
METRIC = re.compile(r"\bM\d+(?:[.,]\d+)?(?=\b|X\d)")
FASTENER = re.compile(r"\b(?:(?:HEX|HEXAGON)(?: HEAD)?|SOCKET HEAD)(?: COUNTERSUNK)? "
                      r"(?:(?:CAP|SET) )?(?:SCREW|BOLT|NUT)\b|\b(?:DIN\s*93[13]|ISO\s*(?:4014|4032))\b")
BOSS = re.compile(r"\b(?:RAISED(?: THREADED)? BOSS|WELD[ -]ON BOSS|WELDED(?: THREADED)? BOSS|"
                  r"BOSS WELDED TO|WELD(?: THE)? BOSS TO|BOSS WELDMENT|SP\s*[24]D? WELD PLATE)\b")
ADJACENT_PART = re.compile(r"\b(?:HOSE CLAMP|HOSE|SCREW|BOLT|NUT|BOSS)\s+"
                           r"(?:MOUNTING\s+|SUPPORT\s+)?(?:BRACKET|PLATE|RETAINER|HOLDER|GUARD)\b")


def non_sheet_reason(description):
    text = re.sub(r"[_\s]+", " ", (description or "").upper()).replace("×", "X")
    text = re.sub(r"(?<=[A-Z])-(?=[A-Z])", " ", text).strip()
    if ADJACENT_PART.search(text):
        return None
    if HOSE_CLAMP.search(text) or HOSE.search(text):
        return HOSE_REASON
    if METRIC.search(text) and FASTENER.search(text):
        return HARDWARE_REASON
    if BOSS.search(text):
        return BOSS_REASON
    return None


def drawing_exclusion(source_name, component_name, flags):
    return (
        next((flag for flag in (flags or []) if flag in REASONS), None)
        or non_sheet_reason(component_name)
        or non_sheet_reason(PurePosixPath(source_name.replace("\\", "/")).stem)
    )


# Notes that only say where a value came from. They do not stop a drawing from being nested.
INFORMATIONAL_PREFIXES = (
    "Info: ", "Stock thickness read from ", "Plate thickness read from ", "Quantity per assembly read from ",
)


def is_informational(flag):
    return str(flag).startswith(INFORMATIONAL_PREFIXES)


def blocking_flags(flags):
    return [flag for flag in (flags or []) if not is_informational(flag)]

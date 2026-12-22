"""Which of HTL's contact persons a form gets.

Contact Person-1 is one of three people, depending on the form's scope of work:
    MEP  -> Sachin Baraskar   the original Contact Person 1 rows (contact_person_1_name /
                              _designation / _mobile)
    HVAC -> Vishal Jadhav     contact_person_1_hvac_name / _designation / _mobile
    ALL  -> Jasraj Chauhan    contact_person_1_all_name / _designation / _mobile  (default)
All are ordinary Company Data rows (category "Contact Persons"), shown together on the Company
page's Contact Person-1 card (frontend/src/components/ContactPersonsCard.jsx) and editable there.

When a form is filled, the person picks the scope on the Fill Form upload step. Every fill path
(rules, alias matching, the AI prompt) then sees ONE Contact Person-1 -- the chosen person -- and
no Contact Person-2 at all: Contact Person-2 is typed in by hand on each form, so its cells are
left blank (see asks_for_contact_person_2).
"""
import re
from types import SimpleNamespace
from typing import Iterable, List, Optional

SCOPES = ("MEP", "HVAC", "ALL")
DEFAULT_SCOPE = "ALL"
CATEGORY = "Contact Persons"
PARTS = ("name", "designation", "mobile")

# HVAC and ALL rows created on startup if missing (main.py). A row that already exists is never
# overwritten, so edits made on the Company page stick. MEP uses the existing Contact Person 1 rows.
# Mobile numbers are not kept in code: enter them on the Company Data page.
SUB_CONTACTS = {
    "HVAC": {"name": "Vishal Jadhav", "designation": "", "mobile": ""},
    "ALL": {"name": "Jasraj Chauhan", "designation": "", "mobile": ""},
}

_SUB_KEY_RE = re.compile(r"^contact_person_1_(mep|hvac|all)_[a-z_]+$")
# Any "contact person" row that is not Contact Person-2 counts as Contact Person-1.
_CP1_RE = re.compile(r"\bcontact person\b|\b(1st|first|primary) contact\b")
_CP2_RE = re.compile(r"\bcontact person (no )?(2|ii|two)\b|\b(2nd|second|alternate|alternative|secondary) contact\b")
_PART_RES = {
    "mobile": re.compile(r"\b(mobile|mob|phone|cell|tel|telephone|contact no|contact number)\b"),
    "designation": re.compile(r"\b(designation|position|title|role)\b"),
    "name": re.compile(r"\bname\b"),
}


def _norm(text) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", str(text or "").lower())).strip()


def normalize_scope(scope: Optional[str]) -> str:
    s = (scope or "").strip().upper()
    return s if s in SCOPES else DEFAULT_SCOPE


def sub_contact_key(scope: str, part: str) -> str:
    if scope == "MEP":
        return f"contact_person_1_{part}"
    return f"contact_person_1_{scope.lower()}_{part}"


def asks_for_contact_person_2(texts: Iterable[str]) -> bool:
    """True when a form cell (its own labels, row text or the heading above it) is about Contact Person-2."""
    return any(_CP2_RE.search(_norm(t)) for t in texts if t)


def _field_text(f) -> str:
    return f"{_norm(f.field_key)} {_norm(f.field_label)}"


def _part_of(f) -> Optional[str]:
    text = _field_text(f)
    for part in ("mobile", "designation", "name"):
        if _PART_RES[part].search(text):
            return part
    if _norm(f.field_label) in ("contact person", "contact person 1", "contact person no 1"):
        return "name"
    return None


def _copy(f, **changes):
    attrs = {k: getattr(f, k, None) for k in (
        "id", "category", "field_key", "field_label", "value", "document_link", "notes",
        "aliases", "confidence", "last_verified", "usage_count", "last_updated")}
    attrs.update(changes)
    attrs["aliases"] = list(attrs.get("aliases") or [])
    return SimpleNamespace(**attrs)


def scoped_company_fields(fields: List, scope: Optional[str]) -> List:
    """The company fields a form fill may use, for the chosen contact scope.

    - Contact Person-2 rows are removed (the person types Contact Person-2 on each form).
    - The HVAC / ALL rows are removed; for those scopes the chosen person's name, designation and
      mobile replace Contact Person-1's (other Contact Person-1 details describe Sachin and are
      dropped). MEP keeps the Contact Person 1 rows as stored.
    Database rows are never modified: overridden rows are returned as detached copies.
    """
    scope = normalize_scope(scope)
    by_key = {f.field_key: f for f in fields}
    chosen = {p: (getattr(by_key.get(sub_contact_key(scope, p)), "value", None) or "").strip() for p in PARTS}
    override = scope != "MEP" and (chosen["name"] or chosen["mobile"])

    out, done = [], set()
    for f in fields:
        text = _field_text(f)
        if _SUB_KEY_RE.match(f.field_key or "") or _CP2_RE.search(text):
            continue
        if override and _CP1_RE.search(text):
            part = _part_of(f)
            if part and chosen.get(part) and part not in done:
                out.append(_copy(f, value=chosen[part]))
                done.add(part)
            continue  # Sachin's details do not apply to the chosen person
        out.append(f)

    if override:
        template = SimpleNamespace(id=None, category=CATEGORY, document_link="", notes="", aliases=[],
                                   confidence="verified", last_verified=None, usage_count=0, last_updated=None)
        for part in PARTS:
            if chosen[part] and part not in done:
                out.append(_copy(template, field_key=f"contact_person_1_{part}",
                                 field_label=f"Contact Person 1 – {part.title()}", value=chosen[part],
                                 aliases=[f"contact person {part}", f"contact person 1 {part}"]))
    return out


def ensure_sub_contact_rows(db) -> int:
    """Create the HVAC / ALL rows if they are missing. Returns how many were added."""
    from models.database import CompanyField
    added = 0
    for scope, parts in SUB_CONTACTS.items():
        for part in PARTS:
            key = sub_contact_key(scope, part)
            if db.query(CompanyField).filter(CompanyField.field_key == key).first():
                continue
            db.add(CompanyField(category=CATEGORY, field_key=key,
                                field_label=f"Contact Person-1 ({scope}) {part.title()}",
                                value=parts[part], document_link="", notes="", aliases=[], confidence="verified"))
            added += 1
    if added:
        db.commit()
    return added

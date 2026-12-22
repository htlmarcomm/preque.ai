"""A hidden knowledge base of past PQs: answers BD gave a client before are reused on that client's next PQ.

Every filled PQ is already kept (filled_forms + its .form_structure.json). When a new PQ comes from the same
business giver ("Acme Bank" again, whatever the form looks like), each empty cell whose question is the same, or
says the same in other words, as a question answered on one of that client's earlier PQs is filled with
that answer. Nothing is shown about it: it fills like any other source.

Strict on purpose: when in doubt, the cell is left as it is.
* Only the same question, or the same words in another order or with filler words ("Name of the
  Company" / "Company Name"). Short questions ("Mobile", "Designation") also need the same section.
* Never a money or date answer (turnover, validity, "last 3 years", amounts): those change between PQs.
* Answers about the project itself (site, city, scope, service, size, schedule, price) only from an
  earlier PQ for the same site (as typed in the name box) and the same service (MEP / HVAC).
* It runs after the company-data passes in routers/forms.py (ai_fill_workbook), so GST, turnover,
  certificates and contacts still come from the current Company Data, never from an old PQ.

No AI call: plain text matching, so the same form fills the same way every time.
"""
import json
import os
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

try:
    from rapidfuzz import fuzz as _fuzz
except Exception:  # rapidfuzz is in requirements.txt; difflib keeps this module importable without it
    _fuzz = None

FORMS_DIR = "uploads/forms"
MAX_EARLIER_FORMS = 10
SAME_FORM_SIMILARITY = 0.9   # share of question texts two forms must have in common to count as the same form
QUESTION_MATCH = 88          # 0-100: how close a new question must be to an earlier one
SHORT_QUESTION_MATCH = 95    # one or two words ("Mobile", "Designation"): needs a near-exact match...
SHORT_SECTION_MATCH = 80     # ...under a similar section, so "Mobile" of one contact is not given to another

_LEGAL_WORDS = {"pvt", "private", "ltd", "limited", "llp", "inc", "co", "company", "corp", "corporation",
                "the", "india", "of", "and", "&"}

# Questions about the project itself (its site, city, scope, service, size, dates, price). The same client
# can come back for another city, building or service, so these are reused only from an earlier PQ for
# the same project / site, never from another one of the client's projects.
_PROJECT_QUESTION = re.compile(
    r"\bsite\b|project (name|title|location|address|value|cost|duration|schedule|start|completion|manager|details)|"
    r"(location|address|place) of (the )?(work|project|site)|work location|\bcity\b|\blocation\b|"
    r"tender|\brfq\b|\brfp\b|enquiry|inquiry|\bbid\b|\bquot|offer|scope of work|\bscope\b|\bservices?\b|"
    r"work package|\bpackage\b|capacity|tonnage|\btr\b|\barea\b|sq ?\.? ?f(ee)?t|sqm|floor|building|tower|wing|"
    r"in-?charge|mobili[sz]ation|lead time|delivery|completion time|time schedule|price|\brate\b|discount",
    re.I)

_CHECK_QUESTION = re.compile(
    r"turn ?over|revenue|sales|profit|net ?worth|solvency|financial|balance sheet|\bp ?& ?l\b|ebitda|"
    r"valid|validity|expir|renew|\bdate\b|\bdated\b|\byears?\b|\bfy\b|financial year|last \d+|since|"
    r"amount|value|cost|rate|crore|\bcr\b|lakh|lac|\brs\b|inr|₹|%|percent|strength|no\.? of employees|manpower",
    re.I)
_CHECK_VALUE = re.compile(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|₹|\brs\.?\b|\binr\b|crore|\bcr\b|lakh|lac", re.I)


def _norm(text) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9&/%₹]+", " ", str(text or "").lower())).strip()


def _sim(a: str, b: str) -> float:
    """0-100 similarity of two texts, ignoring word order."""
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    if _fuzz is not None:
        # token_set alone scores a short question inside a long one as 100 ("Name" in "Name of the
        # authorised signatory"): average it with token_sort, which counts the words left over.
        return (float(_fuzz.token_set_ratio(a, b)) + float(_fuzz.token_sort_ratio(a, b))) / 2
    ta, tb = set(a.split()), set(b.split())
    common = " ".join(sorted(ta & tb))
    ra = " ".join(sorted(ta - tb))
    rb = " ".join(sorted(tb - ta))
    s1, s2 = f"{common} {ra}".strip(), f"{common} {rb}".strip()
    return 100.0 * max(SequenceMatcher(None, common, s1).ratio() if common else 0,
                       SequenceMatcher(None, common, s2).ratio() if common else 0,
                       SequenceMatcher(None, s1, s2).ratio())


_FILLER = {"the", "a", "an", "of", "for", "your", "you", "please", "kindly", "provide", "give", "mention",
           "enter", "state", "specify", "furnish", "to", "be", "is", "are", "if", "any", "by", "in", "with",
           "and", "or", "no", "number", "nos"}


def question_words(text: str) -> list[str]:
    """A question's words, without numbering ("1.", "a)", "iv") and filler words, in order."""
    words = _norm(text).split()
    while words and re.fullmatch(r"\d+|[a-z]|[ivx]+|q\d+", words[0]):
        words = words[1:]
    return [w for w in words if w not in _FILLER]


def same_question(a: str, b: str) -> bool:
    """Two questions that ask the same thing: the same words (in any order, ignoring numbering and filler
    words), or one or two letters apart ("Adress" / "Address"). Anything looser is not the same."""
    wa, wb = question_words(a), question_words(b)
    if not wa or not wb:
        return False
    if sorted(wa) == sorted(wb):
        return True
    ja, jb = " ".join(sorted(wa)), " ".join(sorted(wb))
    return min(len(ja), len(jb)) >= 8 and SequenceMatcher(None, ja, jb).ratio() >= 0.95


def client_words(name: str) -> list[str]:
    return [w for w in _norm(name).replace("&", " ").split() if w not in _LEGAL_WORDS]


def _keys(head: list[str]) -> set:
    """Compact spellings of a run of name words: joined, and as initials (short words kept whole).
    ["a", "b", "c", "bank"] -> {"abcbank", "abcb"}; ["acme", "bank"] -> {"acmebank"}."""
    out = {"".join(head)}
    if len(head) >= 2:
        out.add("".join(w if len(w) <= 2 else w[0] for w in head))
    return {k for k in out if len(k) >= 3}


def _client_split(wa: list[str], wb: list[str]) -> tuple[int, int] | None:
    """How many leading words of each name are the client ("ABCB" | "A B C Bank"), the rest
    being the site or project ("Goregaon office"); None when the two names are different clients."""
    best = None
    for n in range(1, len(wa) + 1):
        ka = _keys(wa[:n])
        for m in range(1, len(wb) + 1):
            if ka & _keys(wb[:m]) and (best is None or n + m < sum(best)):
                best = (n, m)
    if best:
        return best
    # a one-word client name the other's first word starts with: "Acme Tower" / "Acmebank Tower"
    if len(wa[0]) >= 4 and wb[0].startswith(wa[0]) or len(wb[0]) >= 4 and wa[0].startswith(wb[0]):
        return 1, 1
    # a typo in an otherwise identical name ("Rao Rao" / "Rao & Rao")
    ja, jb = "".join(wa), "".join(wb)
    if min(len(ja), len(jb)) >= 6 and SequenceMatcher(None, ja, jb).ratio() >= 0.92:
        return len(wa), len(wb)
    return None


def _name_parts(name: str) -> list[str]:
    """A name typed as "Project — Client" ("Hinduja House — JLL") is compared part by part."""
    parts = [p for p in re.split(r"\s[-–—|/]\s|[–—|(),]", str(name or "")) if client_words(p)]
    return parts or [str(name or "")]


def same_client(a: str, b: str) -> bool:
    """True when two typed names are the same client, whatever the site: "ABCB Andheri" and
    "A.B.C. Bank - Bangalore", "Acme Tower" and "Acmebank Park". Not "Rao" and "Tech Rao".
    Two companies of one group that start with the same word ("Tata Projects", "Tata Steel") count as
    the same client; their answers are always shown with the PQ they came from."""
    return any(_client_split(client_words(x), client_words(y)) for x in _name_parts(a) for y in _name_parts(b))


_SITE_FILLER = {"office", "site", "project", "projects", "building", "new", "pq", "prequalification", "pre",
                "qualification", "works", "work"}


def same_project(a: str, b: str) -> bool:
    """Same client AND the same site / project, from what follows the client's name: "ABCB Andheri" and
    "A.B.C. Bank - Andheri office" yes; "ABCB Andheri" and "ABCB Bangalore" no; "Rao Plant
    J4" and "Rao Plant J2 J3" no; "ABCB" and "ABCB Andheri" no (no site to compare)."""
    for x in _name_parts(a):
        for y in _name_parts(b):
            wa, wb = client_words(x), client_words(y)
            split = _client_split(wa, wb)
            if not split:
                continue
            site_a = {w for w in wa[split[0]:] if w not in _SITE_FILLER}
            site_b = {w for w in wb[split[1]:] if w not in _SITE_FILLER}
            # the other part of a "Project — Client" name is the project
            other_a = {w for p in _name_parts(a) if p != x for w in client_words(p)} - _SITE_FILLER
            other_b = {w for p in _name_parts(b) if p != y for w in client_words(p)} - _SITE_FILLER
            site_a |= other_a
            site_b |= other_b
            if site_a and site_b and (site_a <= site_b or site_b <= site_a):
                return True
    return False


def same_service(a: str | None, b: str | None) -> bool:
    """Not the same project when both PQs name a service (MEP / HVAC) and they differ; "ALL" or a PQ
    saved before the service was recorded says nothing either way."""
    a, b = (str(a or "").strip().upper(), str(b or "").strip().upper())
    return not (a and b and "ALL" not in (a, b) and a != b)


def is_project_question(question: str) -> bool:
    return bool(_PROJECT_QUESTION.search(question or ""))


def needs_check(question: str, value: str) -> bool:
    """A question or answer about money or dates (turnover, validity, amounts, a full date): these go
    stale between PQs, so they are never taken from an old one."""
    return bool(_CHECK_QUESTION.search(question or "") or _CHECK_VALUE.search(str(value or "")))


def _month_year(dt) -> str:
    try:
        return dt.strftime("%b %Y")
    except Exception:
        return ""


@dataclass
class EarlierAnswer:
    sheet: str
    cell: str
    question: str      # the cell's own label(s)
    context: str       # its row / section, to tell two "Mobile" cells apart
    value: str
    form_id: int


@dataclass
class EarlierForm:
    id: int
    client_name: str
    filename: str
    created_at: object
    questions: dict          # sheet -> set of normalised question texts
    answers: dict            # "Sheet!A1" -> EarlierAnswer
    same_project: bool = False  # for the same site / project as the new PQ (see same_project)

    @property
    def title(self) -> str:
        when = _month_year(self.created_at)
        return f"{self.client_name} PQ" + (f", {when}" if when else "")


def _structure_fields(structure: dict) -> dict:
    """"Sheet!A1" -> {labels, row_context, section} from a saved .form_structure.json."""
    out = {}
    for sheet_name, sheet in ((structure or {}).get("sheets") or {}).items():
        for section in sheet.get("sections") or []:
            for f in section.get("fillable_fields") or []:
                if f.get("cell"):
                    out[f"{sheet_name}!{f['cell']}"] = f
    return out


def _structure_questions(structure: dict) -> dict:
    """sheet -> set of the form's own (printed) texts, used to recognise the same form again."""
    out = {}
    for sheet_name, sheet in ((structure or {}).get("sheets") or {}).items():
        texts = set()
        for section in sheet.get("sections") or []:
            for row in section.get("rows") or []:
                for c in row.get("cells") or []:
                    v = c.get("value")
                    if v and v != "EMPTY":
                        t = _norm(v)
                        if t and not re.fullmatch(r"[\d ./-]+", t):
                            texts.add(t)
        out[sheet_name] = texts
    return out


def _load_structure(filename: str, forms_dir: str) -> dict:
    path = os.path.join(forms_dir, f"{filename}.form_structure.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _earlier_form(form, forms_dir: str) -> EarlierForm | None:
    structure = _load_structure(form.original_filename or "", forms_dir)
    fields = _structure_fields(structure)
    answers = {}
    for key, entry in (form.filled_data or {}).items():
        if "!" not in key:
            continue
        sheet, cell = key.split("!", 1)
        if not re.fullmatch(r"[A-Z]{1,3}\d+", cell):
            continue
        value = entry.get("value") if isinstance(entry, dict) else entry
        value = "" if value is None else str(value).strip()
        if not value:
            continue
        f = fields.get(key) or {}
        labels = [l for l in (f.get("labels") or []) if l]
        if not labels and isinstance(entry, dict):
            shown = str(entry.get("label") or "")
            labels = [shown.split(" - ", 1)[1] if " - " in shown else shown]
        answers[key] = EarlierAnswer(sheet, cell, " ".join(labels), " ".join(
            x for x in (f.get("row_context") or "", f.get("section") or "") if x), value, form.id)
    if not answers:
        return None
    return EarlierForm(form.id, form.client_name or "", form.original_filename or "", form.created_at,
                       _structure_questions(structure), answers)


@dataclass
class ClientMemory:
    """The earlier PQs of one client, newest first, and the answers taken from them for a new form."""
    client_name: str
    forms: list = field(default_factory=list)          # EarlierForm, newest first
    same_form: EarlierForm | None = None               # the newest earlier form that IS this form
    used: dict = field(default_factory=dict)           # "Sheet!A1" -> {"from", "form_id", "check", "how"}

    @classmethod
    def load(cls, db, client_name: str, new_structure: dict | None = None, exclude_id: int | None = None,
             forms_dir: str = FORMS_DIR, scope: str | None = None) -> "ClientMemory":
        """scope: the service of the new PQ (MEP / HVAC / ALL, chosen at upload)."""
        from models.database import FilledForm
        mem = cls(client_name)
        if not (client_name or "").strip():
            return mem
        rows = (db.query(FilledForm).filter(FilledForm.form_type == "excel")
                .order_by(FilledForm.created_at.desc()).limit(500).all())
        for form in rows:
            if form.id == exclude_id or not same_client(client_name, form.client_name or ""):
                continue
            ef = _earlier_form(form, forms_dir)
            if ef:
                ef.same_project = (same_project(client_name, ef.client_name)
                                   and same_service(scope, getattr(form, "contact_scope", None)))
                mem.forms.append(ef)
            if len(mem.forms) >= MAX_EARLIER_FORMS:
                break
        if new_structure:
            mem.same_form = mem._find_same_form(_structure_questions(new_structure))
        return mem

    def _find_same_form(self, new_questions: dict) -> EarlierForm | None:
        for ef in self.forms:
            if set(ef.questions) != set(new_questions):
                continue
            a = set().union(*ef.questions.values()) if ef.questions else set()
            b = set().union(*new_questions.values()) if new_questions else set()
            if a and b and len(a & b) / len(a | b) >= SAME_FORM_SIMILARITY:
                return ef
        return None

    def answer(self, sheet: str, cell: str, labels: list[str], context: str = "") -> str | None:
        """An answer for one empty cell of the new form from the client's earlier PQs, or None when no
        earlier question is clearly the same one. Records where it came from in self.used."""
        if not self.forms:
            return None
        key = f"{sheet}!{cell}"
        question = " ".join(l for l in labels if l)
        if not question_words(question):
            return None
        short = len(question_words(question)) <= 1  # "Mobile", "Designation": need the same heading too

        def usable(ef: EarlierForm, a: EarlierAnswer) -> bool:
            text = f"{question} {a.question}"
            if needs_check(text, a.value):
                return False                       # money / dates: never from an old PQ
            if is_project_question(text) and not ef.same_project:
                return False                       # another site or service of this client
            return True

        candidates = []
        if self.same_form and key in self.same_form.answers:
            candidates.append((self.same_form, self.same_form.answers[key]))
        for ef in self.forms:                      # newest first
            candidates.extend((ef, a) for a in ef.answers.values())
        for ef, a in candidates:
            if not same_question(question, a.question):
                continue
            if short and not (context and a.context and same_question(context, a.context)
                              or _sim(context, a.context) >= 90):
                continue                           # "Mobile" of which contact? only under the same heading
            if not usable(ef, a):
                continue
            return self._use(key, a, ef, question, "same question")
        return None

    def _use(self, key: str, hit: EarlierAnswer, ef: EarlierForm, question: str, how: str) -> str:
        text = f"{question} {hit.question}"
        self.used[key] = {"from": ef.title, "form_id": ef.id, "how": how,
                          "check": needs_check(text, hit.value) or is_project_question(text)}
        return hit.value

    def summary(self) -> dict:
        return {
            "earlier_forms": [{"id": f.id, "client_name": f.client_name, "title": f.title,
                               "same_project": f.same_project} for f in self.forms],
            "same_form": self.same_form.title if self.same_form else None,
            "reused": len(self.used),
            "to_check": sum(1 for u in self.used.values() if u["check"]),
        }

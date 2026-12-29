"""Phone candidates: normalisation, line type, name binding and tier.

Pure functions and no network access, so every rule here is unit-tested.

Two facts are encoded on purpose:
* United States and Canada (+1, the NANP numbering plan) share number ranges between
  mobiles and landlines, and number portability moves numbers between them, so the
  number alone cannot tell them apart. Line type stays "unknown" unless a carrier
  lookup ran.
* India gives mobiles their own ranges (10 digits starting 6-9), so the numbering
  plan in `phonenumbers` classifies them reliably.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlparse

try:
    import phonenumbers as pn
    from phonenumbers import PhoneNumberType as PT
except ImportError:  # pragma: no cover
    pn = None
    PT = None

BINDINGS = ("same_node", "same_block", "same_document", "none")
MOBILE, FIXED, UNKNOWN, VOIP = "mobile", "fixed_line", "unknown", "voip"
TIER_CONFIDENCE = {"A": 0.80, "B": 0.65, "C": 0.60}
PDF_WINDOW = 300                      # same_document: name within 300 characters of the number

# Numbers that must never sit in a person row, whatever their binding.
NOT_PERSONAL_TYPES = frozenset({"toll_free", "premium_rate", "shared_cost", "uan", "voicemail", "forwarding"})
# Carriers whose numbers are virtual (VoIP / programmable telephony): demoted.
VOIP_CARRIER_RE = re.compile(
    r"bandwidth|twilio|telnyx|plivo|vonage|nexmo|google voice|onvoy|inteliquent|sinch|"
    r"textnow|ringcentral|commio|peerless|\bvoip\b|skype",
    re.I,
)

EXT_RE = re.compile(r"\s*(?:(?:ext|extn|extension)\.?\s*|x\s*|#\s*|,\s*)(\d{1,6})\s*$", re.I)
WA_HOSTS = ("wa.me", "api.whatsapp.com", "web.whatsapp.com", "whatsapp.com")
WIDGET_HOST_RE = re.compile(r"elfsight|wati|interakt|whatsapp", re.I)
WA_URL_RE = re.compile(
    r"(?:https?:)?//(?:wa\.me/\+?\d{6,15}|(?:api|web)\.whatsapp\.com/send/?\?[^\s\"'<>]*phone=\+?\d{6,15}"
    r"|(?:www\.)?whatsapp\.com/send/?\?[^\s\"'<>]*phone=\+?\d{6,15})[^\s\"'<>]*|whatsapp://send\?[^\s\"'<>]*",
    re.I,
)


# --------------------------------------------------------------------------
# Region and normalisation
# --------------------------------------------------------------------------
def region_for_domain(domain: str) -> str:
    """Default region for numbers written without a country code, from the TLD."""
    d = (domain or "").lower().rstrip(".")
    if d.endswith(".in"):                 # .in, .co.in, .org.in, ...
        return "IN"
    if d.endswith(".us"):
        return "US"
    if d.endswith(".uk"):                 # .co.uk, .org.uk, ...
        return "GB"
    return "US"


def page_regions(domain: str, text: str, hint: str | None = None) -> tuple[str, ...]:
    """Regions for scanning free text. The IN fallback for .com-style domains is used only
    when the text itself points at India (+91 or 'India'), so order numbers and IDs on US
    pages are not read as Indian mobiles."""
    regs = regions_for(domain, hint)
    if len(regs) > 1 and not re.search(r"\+\s?91|\bIndia\b", text or ""):
        return regs[:1]
    return regs


def regions_for(domain: str, hint: str | None = None) -> tuple[str, ...]:
    """Regions to try, in order. A TLD that names a country is the only region tried.
    Other TLDs (.com, .org, ...) default to US and fall back to IN, because many Indian
    companies use .com and their local numbers are invalid as US numbers."""
    if hint:
        return (hint,)
    d = (domain or "").lower().rstrip(".")
    if d.endswith((".in", ".us", ".uk")):
        return (region_for_domain(d),)
    return ("US", "IN")


def split_extension(raw: str) -> tuple[str, str]:
    """Pull an extension (ext|x|#|,) off the end first, then return (base, ext)."""
    s = unquote(raw or "").strip()
    if s.lower().startswith("tel:"):
        s = s[4:]
    s = s.split(";", 1)[0].strip()               # tel: parameters such as ;phone-context=
    m = EXT_RE.search(s)
    if m and len(re.sub(r"\D", "", s[: m.start()])) >= 7:
        return s[: m.start()].strip(), m.group(1)
    return s, ""


_TYPE_NAMES = {}


def type_name(t) -> str:
    if not _TYPE_NAMES and PT is not None:
        for k, v in vars(PT).items():
            if k.isupper():
                _TYPE_NAMES[v] = k.lower()
    return _TYPE_NAMES.get(t, "unknown")


@dataclass
class Phone:
    raw: str
    e164: str
    ext: str = ""
    phone_type: str = "unknown"          # phonenumbers number type (or "forwarding")
    region: str = ""
    line_type: str = UNKNOWN             # mobile | fixed_line | voip | unknown
    line_type_confidence: str = ""       # high | medium | "" (unknown)
    carrier: str = ""
    carrier_checked: bool = False

    @property
    def nanp(self) -> bool:
        return self.e164.startswith("+1")

    def international(self) -> str:
        if pn is None:
            return self.e164
        try:
            return pn.format_number(pn.parse(self.e164, None), pn.PhoneNumberFormat.INTERNATIONAL)
        except Exception:
            return self.e164


def line_type_for(region: str, ptype: str, country_code: int) -> tuple[str, str]:
    """(line_type, confidence) from the numbering plan alone."""
    if country_code == 1:                                   # US, CA and the rest of NANP
        return UNKNOWN, ""
    conf = "high" if region == "IN" else "medium"
    if ptype == "mobile":
        return MOBILE, conf
    if ptype == "fixed_line":
        return FIXED, conf
    return UNKNOWN, ""


def normalize(raw: str, regions: tuple[str, ...] = ("US",)) -> Phone | None:
    """Parse a raw number. None unless phonenumbers says it is a valid number."""
    if pn is None:
        raise RuntimeError("phonenumbers is not installed: pip install -r requirements.txt")
    base, ext = split_extension(raw)
    digits = re.sub(r"\D", "", base)
    if not 7 <= len(digits) <= 15:
        return None
    for region in regions:
        try:
            num = pn.parse(base, region)
        except pn.NumberParseException:
            continue
        if not pn.is_valid_number(num):
            continue
        ext = ext or (num.extension or "")
        num.extension = None
        ptype = type_name(pn.number_type(num))
        reg = pn.region_code_for_number(num) or region
        line, conf = line_type_for(reg, ptype, num.country_code)
        return Phone(raw=(raw or "").strip()[:80], e164=pn.format_number(num, pn.PhoneNumberFormat.E164),
                     ext=ext, phone_type=ptype, region=reg, line_type=line, line_type_confidence=conf)
    return None


def find_numbers(text: str, regions: tuple[str, ...]) -> list[tuple[int, int, Phone]]:
    """All valid numbers in free text as (start, end, Phone), first region wins a span."""
    if pn is None:
        raise RuntimeError("phonenumbers is not installed: pip install -r requirements.txt")
    out: list[tuple[int, int, Phone]] = []
    taken: list[tuple[int, int]] = []
    for region in regions:
        try:
            matches = list(pn.PhoneNumberMatcher(text, region, leniency=pn.Leniency.VALID))
        except Exception:
            continue
        for m in matches:
            if any(m.start < e and s < m.end for s, e in taken):
                continue
            ph = normalize(m.raw_string, (region,))
            if ph is None:
                continue
            if m.number.extension and not ph.ext:
                ph.ext = m.number.extension
            taken.append((m.start, m.end))
            out.append((m.start, m.end, ph))
    out.sort(key=lambda t: t[0])
    return out


# --------------------------------------------------------------------------
# WhatsApp
# --------------------------------------------------------------------------
def parse_whatsapp_url(url: str) -> str | None:
    """'+<digits>' from a wa.me / api.whatsapp.com / whatsapp:// URL, else None."""
    u = (url or "").strip()
    low = u.lower()
    if low.startswith("whatsapp://"):
        q = parse_qs(urlparse(u).query)
        digits = re.sub(r"\D", "", (q.get("phone") or [""])[0])
    else:
        if u.startswith("//"):
            u = "https:" + u
        p = urlparse(u)
        host = (p.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host == "wa.me":
            digits = re.sub(r"\D", "", unquote(p.path.strip("/").split("/", 1)[0]))
        elif host in WA_HOSTS:
            digits = re.sub(r"\D", "", (parse_qs(p.query).get("phone") or [""])[0])
        else:
            return None
    return "+" + digits if 8 <= len(digits) <= 15 else None


# --------------------------------------------------------------------------
# Names near numbers
# --------------------------------------------------------------------------
HONORIFIC = r"(?:Mr|Mrs|Ms|Miss|Dr|Prof|Shri|Smt|Sri|Kumari|Er|Adv|CA|Capt|Col|MR|MRS|MS|DR|PROF|SHRI|SMT|SRI)\.?"
PERSON_TITLE_RE = re.compile(
    r"\b(?:proprietor|owner|co-?founder|founder|ceo|cto|cio|ciso|coo|cfo|md|managing director|director|"
    r"partner|manager|head|chairman|chairperson|president|vice president|vp|general manager|gm|"
    r"secretary|registrar|superintendent|dean|principal|officer|engineer|executive|consultant|"
    r"administrator|in-?charge|incharge|chief)\b",
    re.I,
)
_TOK = r"[A-Z][A-Za-z'’-]{1,19}(?![A-Za-z0-9])"
_INIT = r"[A-Z]\.?"
_NAME = rf"(?:(?:{_INIT}\s*){{0,2}}{_TOK}(?:\s+(?:{_INIT}\s+)?{_TOK}){{1,2}}|(?:{_INIT}\s*){{1,2}}{_TOK})"
_LABEL = (r"(?:contact\s+person|contact\s+name|name\s+of\s+(?:the\s+)?(?:contact|officer|person|owner)|"
          r"concerned\s+person|person\s+name|proprietor|owner|attn|attention|"
          r"authori[sz]ed\s+(?:person|signatory|official)|officer\s+name|(?<![A-Za-z] )(?<![A-Za-z])name)")
NAME_PATTERNS = (
    ("honorific", re.compile(rf"\b{HONORIFIC}\s+(?P<name>{_NAME})")),
    # Only the label ignores case: names must still be capitalised.
    ("label", re.compile(rf"\b(?P<label>(?i:{_LABEL}))\s*[:\-–]\s*(?:{HONORIFIC}\s+)?(?P<name>{_NAME})")),
    ("titled", re.compile(rf"(?P<name>{_TOK}(?:\s+{_TOK}){{1,2}})\s*(?:,|\(|–|-|\|)\s*(?P<title>[A-Za-z .&-]{{2,40}})")),
)
NAME_STOP = frozenset("""
about account accounts address admin agency apartment area associates avenue bank bazar block board branch
building call care careers center centre city clinic co college colony company complex contact corp corporate
corporation customer delhi department dept desk digital east email enquiry enterprises estate exports fax floor
follow foundation global group head help home hospital house imports inc india industrial industries info
international labs lane limited llc llp ltd main mall management marg market marketing medical mobile mumbai
nagar new north office opposite park phone pharma phase plot private pvt road room sales sector service
services shop society solutions south street suite support systems team technologies technology tel telephone
the tower traders trading unit university us village west whatsapp wing works york
name person persons details number no contact staff faculty section establishment recruitment
assistant associate deputy joint additional senior junior principal registrar dean officer officers
director manager head chief secretary superintendent engineer executive consultant administrator
coordinator professor lecturer clerk accountant receptionist reception incharge in-charge chairman
chairperson president proprietor owner partner founder ceo cto cfo coo hr hod gm md vp admission admissions
designation department dept email mail mob ph extn ext fax address landline cell timings hours mon
""".split())


@dataclass
class Name:
    start: int
    end: int
    tokens: tuple
    title: str = ""
    cue: str = ""

    @property
    def first(self) -> str:
        return self.tokens[0].rstrip(".")

    @property
    def last(self) -> str:
        return self.tokens[-1].rstrip(".")

    @property
    def full(self) -> str:
        return " ".join(self.tokens)


def _clean_token(t: str, company_words: frozenset) -> bool:
    """A word that can be part of a person's name."""
    core = t.rstrip(".")
    if len(core) < 2:
        return t[:1].isupper()                     # an initial such as "K." or "K"
    if not t[0].isupper():
        return False
    low = t.lower().strip(".'’-")
    if low in NAME_STOP or low in company_words or not low.replace("-", "").replace("'", "").isalpha():
        return False
    # "AR", "HR", "IIT": short all-capital words are abbreviations, not names.
    if core.isupper() and len(core) <= 3 and not t.endswith("."):
        return False
    return True


def _name_tokens(s: str, company_words: frozenset = frozenset(), trim: str = ""):
    """(tokens, start, end) of the name inside `s`, or None.
    trim="tail" stops at the first word that cannot be a name ("Asha Rao Name of ..." keeps
    "Asha Rao"); trim="head" drops such words at the front ("Contact Asha Rao, Director");
    with no trim one bad word rejects the whole candidate."""
    spans = [(m.group().rstrip(",;:"), m.start()) for m in re.finditer(r"\S+", s)]
    spans = [(t, p) for t, p in spans if t]
    if trim == "head":
        while spans and not _clean_token(spans[0][0], company_words):
            spans.pop(0)
    kept = []
    for tok, pos in spans:
        if not _clean_token(tok, company_words):
            if trim == "tail":
                break
            return None
        kept.append((tok, pos))
    # Initials at the end are not a surname.
    while kept and len(kept[-1][0].rstrip(".")) < 2:
        kept.pop()
    full = [t for t, _ in kept if len(t.rstrip(".")) >= 2]
    if not full or len(kept) < 2 or len(kept) > 5:
        return None
    toks = tuple(t if not t.isupper() or len(t) <= 2 else t.capitalize() for t, _ in kept)
    return toks, kept[0][1], kept[-1][1] + len(kept[-1][0])


def name_tokens(s: str, company: str = "") -> tuple | None:
    """Tokens of a full name given on its own (JSON-LD, registries), or None."""
    words = frozenset(w.lower() for w in re.findall(r"[A-Za-z]{3,}", company or ""))
    got = _name_tokens(s or "", words)
    return got[0] if got else None


def find_names(text: str, known: tuple | list = (), company: str = "", by_line: bool = False) -> list[Name]:
    """Names in `text`: names already found on the site, plus names with a cue
    (an honorific, a label such as 'Contact person:', or a job title right after).
    A capitalised pair with no cue is ignored: on contact pages it is usually a place.
    by_line (documents): a name that is complete on its own line does not run into the next
    one ("Sulakshna Chopra" / "Tutor"); a name that is really wrapped is still read whole."""
    company_words = frozenset(w.lower() for w in re.findall(r"[A-Za-z]{3,}", company or ""))
    found: list[Name] = []

    def add(n: Name) -> None:
        if any(n.start < o.end and o.start < n.end for o in found):
            return
        found.append(n)

    for full in known:
        if not full:
            continue
        for m in re.finditer(r"\b" + r"\s+".join(re.escape(t) for t in full.split()) + r"\b", text):
            add(Name(m.start(), m.end(), tuple(full.split()), cue="known"))
    for cue, rx in NAME_PATTERNS:
        for m in rx.finditer(text):
            title = ""
            if cue == "titled":
                title = m.group("title").strip()
                if not PERSON_TITLE_RE.match(title):
                    continue
            elif cue == "label":
                lab = m.group("label").lower()
                if PERSON_TITLE_RE.search(lab):
                    title = m.group("label").strip().title()
            name, base, got = m.group("name"), m.start("name"), None
            trim = "head" if cue == "titled" else "tail"
            if by_line and "\n" in name:            # a title follows its name, other cues come before it
                cut = name.rindex("\n") + 1 if trim == "head" else 0
                line = name[cut:] if trim == "head" else name[:name.index("\n")]
                got = _name_tokens(line, company_words, trim=trim)
                if got:
                    base += cut
            got = got or _name_tokens(name, company_words, trim=trim)
            if not got:
                continue
            toks, a, b = got
            add(Name(base + a, base + b, toks, title=title[:60], cue=cue))
    found.sort(key=lambda n: n.start)
    return found


def nearest_name(names: list[Name], start: int, end: int, window: int | None = None) -> Name | None:
    """Closest name to the span [start, end); names before the number win ties."""
    best, best_d = None, None
    for n in names:
        if n.end <= start:
            d = start - n.end
        elif n.start >= end:
            d = n.start - end + 1             # a name after the number is slightly worse
        else:
            d = 0
        if window is not None and d > window:
            continue
        if best_d is None or d < best_d:
            best, best_d = n, d
    return best


# --------------------------------------------------------------------------
# Record, tier, scoring
# --------------------------------------------------------------------------
def compute_tier(binding: str, line_type: str, ext: str = "", phone_type: str = "") -> str:
    """A = node/block + mobile; B = document + mobile; C = any binding + fixed line with
    extension; D = everything else (no binding, unknown line type, not personal)."""
    if phone_type in NOT_PERSONAL_TYPES:
        return "D"
    if line_type == MOBILE and binding in ("same_node", "same_block"):
        return "A"
    if line_type == MOBILE and binding == "same_document":
        return "B"
    if line_type == FIXED and ext and binding in BINDINGS:
        return "C"
    return "D"


@dataclass
class Record:
    """The shared shape every source module returns."""
    source: str                     # onpage | documents | tenders | directories | registry
    source_url: str
    domain: str
    phone: Phone
    binding: str = "none"
    first: str = ""
    last: str = ""
    title: str = ""
    company: str = ""
    whatsapp: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def tier(self) -> str:
        if self.binding != "none" and not (self.first and self.last):
            return "D"
        return compute_tier(self.binding, self.phone.line_type, self.phone.ext, self.phone.phone_type)

    @property
    def named(self) -> bool:
        return bool(self.first and self.last) and self.binding != "none"

    def name_key(self) -> tuple:
        return (_key(self.first), _key(self.last))

    def phone_key(self) -> tuple:
        return (self.phone.e164, self.phone.ext)


def _key(s: str) -> str:
    import unicodedata
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower())


def record_from_name(source: str, url: str, domain: str, phone: Phone, binding: str,
                     name: Name | None, company: str = "", whatsapp: bool = False) -> Record:
    if name is None or binding == "none":
        return Record(source, url, domain, phone, "none", company=company, whatsapp=whatsapp)
    return Record(source, url, domain, phone, binding, first=name.first, last=name.last,
                  title=name.title, company=company, whatsapp=whatsapp)


_BIND_RANK = {b: i for i, b in enumerate(BINDINGS)}
_TIER_RANK = {"A": 0, "B": 1, "C": 2, "D": 3}


def dedupe_records(records: list[Record]) -> list[Record]:
    """One record per number (+extension). The strongest binding wins. A number bound
    equally strongly to two different people is a shared line: it loses its binding."""
    groups: dict[tuple, list[Record]] = {}
    for r in records:
        groups.setdefault(r.phone_key(), []).append(r)
    out = []
    for recs in groups.values():
        recs.sort(key=lambda r: (_TIER_RANK[r.tier], _BIND_RANK.get(r.binding, 9)))
        best = recs[0]
        wa = any(r.whatsapp for r in recs)
        if best.named:
            rivals = {r.name_key() for r in recs if r.named and r.binding == best.binding}
            if len(rivals) > 1:
                best = Record(best.source, best.source_url, best.domain, best.phone, "none",
                              company=best.company, whatsapp=wa)
        best.whatsapp = wa
        out.append(best)
    return out


@dataclass
class Assigned:
    people: list = field(default_factory=list)      # A/B, or C when the domain has no A/B
    company: list = field(default_factory=list)     # every C
    unbound: list = field(default_factory=list)     # every D


def assign(records: list[Record]) -> Assigned:
    """The one scorer: tier every record and route it. Rule: D never reaches people;
    C reaches people only when the domain has no A or B."""
    res = Assigned()
    recs = dedupe_records(records)
    by_domain: dict[str, list[Record]] = {}
    for r in recs:      # tender rows can lack a domain: the organisation stands in for it
        by_domain.setdefault(r.domain or "org:" + r.company.lower(), []).append(r)
    for _domain, rs in by_domain.items():
        has_ab = any(r.tier in ("A", "B") for r in rs)
        for r in sorted(rs, key=lambda r: (_TIER_RANK[r.tier], r.last, r.first, r.phone.e164)):
            t = r.tier
            if t in ("A", "B"):
                res.people.append(r)
            elif t == "C":
                res.company.append(r)
                if not has_ab:
                    res.people.append(r)
            else:
                res.unbound.append(r)
    return res


def phone_fields(r: Record) -> dict:
    """CSV columns for one record."""
    return {
        "phone": r.phone.international(),
        "phone_raw": r.phone.raw,
        "phone_e164": r.phone.e164,
        "phone_type": r.phone.phone_type,
        "phone_ext": r.phone.ext,
        "whatsapp": "yes" if r.whatsapp else "",
        "binding": r.binding,
        "tier": r.tier,
        "line_type": r.phone.line_type,
        "line_type_confidence": r.phone.line_type_confidence,
        "dnd_status": "",
        "source_url": r.source_url,
    }


# --------------------------------------------------------------------------
# Carrier lookup result (the HTTP call lives in carrier.py)
# --------------------------------------------------------------------------
def apply_carrier(phone: Phone, result: dict) -> Phone:
    """Fold a carrier lookup into a Phone. Mobile carriers make the line type 'mobile'
    (the tier is then recomputed, which promotes it); VoIP carriers such as Bandwidth
    or Twilio are demoted to 'voip', which can never be tier A or B."""
    phone.carrier_checked = True
    if not result or not result.get("valid"):
        return phone
    carrier = str(result.get("carrier") or "")[:80]
    lt = str(result.get("line_type") or "").lower()
    phone.carrier = carrier
    if lt == "voip" or VOIP_CARRIER_RE.search(carrier):
        phone.line_type, phone.line_type_confidence = VOIP, "high"
    elif lt == "mobile":
        phone.line_type, phone.line_type_confidence = MOBILE, "high"
    elif lt == "landline":
        phone.line_type, phone.line_type_confidence = FIXED, "high"
    return phone

"""Rule-based classifier for job-application emails.

Rules are plain regexes so you can read and tweak them. Order matters: a
rejection often mentions "interview" or "offer" ("we're unable to extend an
offer"), so rejections are checked first. Interview/assessment rules look for
an actual invitation, because confirmation emails often describe the whole
process ("Apply -> Assessment -> Interview"). For the same reason a phrase only counts when
nothing earlier in its sentence makes it a maybe: "If we think you might be a good fit, we'll
contact you to set up an interview" is a confirmation, not an invitation.

The company comes from the email's structure rather than lists of known senders: the
display name, the address and the text each vote for a company, and the one with the
most support wins (see extract_company).

The patterns were tuned on real ATS mail (Workday, iCIMS, Greenhouse, Ashby,
Dayforce, SuccessFactors, Oracle, ADP, Paradox, Indeed). Add a test case in
tests/test_classify.py when you find one it gets wrong.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from email.utils import parseaddr

from .. import db

FLAGS = re.I | re.S


@dataclass
class Classification:
    status: str
    company: str | None
    title: str | None
    reason: str


# Things that look like job mail but aren't about an application you made.
NOISE = re.compile(
    r"job alert|jobs? (you may|you might|for you)|recommended jobs?|new jobs? (match|for|in|similar)|is hiring|"
    r"apply now|jobs? (similar|picked)|top job picks|people are viewing|who viewed your|"
    r"webinar|newsletter|unsubscribe from (this|these) alerts|your job search|career fair|"
    r"complete your profile|we('| a)re hiring|pre-approved",
    FLAGS,
)

RULES: list[tuple[str, re.Pattern]] = [
    ("rejected", re.compile(
        r"unfortunately|malheureusement|regret(fully)? (to|must) inform|"
        r"not (to )?(be )?mov(e|ing) forward|decided to (move|proceed|pursue|go) [^.]{0,60}(other|candidates whose)|"
        r"(chosen|decided|opted) to (move|proceed|go) forward with (other|another|a different|candidates)|"
        r"(other|another) (qualified )?candidates?|no longer (being )?consider|no longer able to move forward|"
        r"position has (now )?been filled|(have|has) (now )?filled (this|the) (role|position)|"
        r"(have|has) not been selected|were not selected|was not selected|not selected (for|at this time)|"
        r"will not be (moving|proceeding|progressing|pursuing)|not (be )?proceeding with your|"
        r"unable to (offer|extend|move)|not a (fit|match) (at this time|for this)|decided not to proceed|"
        r"won'?t be moving forward|moved forward in the process|moved to the next step[^.]{0,80}not selected|"
        r"after (careful|thorough|thoughtful) (consideration|review)[^.]{0,80}\b(not|other)\b",
        FLAGS)),
    ("offer", re.compile(
        r"pleased to (extend|offer)|offer letter|offer of employment|extend (you )?an offer|"
        r"congratulations[^.]{0,80}offer|formal offer|verbal offer|your offer (from|with|at)|"
        r"excited to (offer|welcome you to the team)",
        FLAGS)),
    ("interview", re.compile(
        r"invit(e|ed|ing) you (to|for) (an? |the )?(\w+ ){0,2}(interview|conversation|chat|call|meet)|"
        r"interview (invitation|invite|request|confirmation|scheduled|details)|"
        r"(schedule|book|set up) (a|an|your) (\w+ )?(interview|call|chat|conversation|time|meeting|slot)|"
        r"(share|provide|send) (us )?your availability|next round|phone screen|recruiter (call|screen)|"
        r"(like|love|want) to (speak|chat|meet|talk) with you|move you forward to|"
        r"your (in-person |phone |video |virtual |technical |final )?interview (at|with|for|is|has|on)|"
        r"calendly\.com|goodtime\.io",
        FLAGS)),
    ("assessment", re.compile(
        r"(complete|take|start) (the |an |a |your )?(\w+ ){0,3}(assessment|evaluation|challenge|test)\b|"
        r"invitation (to|à) (complete|take|passer)|(online|technical|coding|video|cognitive) (assessment|challenge|test)|"
        r"take[- ]home|hackerrank\.com|codesignal\.com|codility\.com|hirevue|karat\.com|knockri|pymetrics|"
        r"passer l.?évaluation|aptitude test",
        FLAGS)),
    ("applied", re.compile(
        r"thank(s| you) for (applying|your application|submitting|your interest in|starting your application)|"
        r"(received|receipt of|have) your (job )?application|application (has been |was )?(received|submitted|sent)|"
        r"your application (to|for|with|at|was sent)|we('ve|’ve| have) received your|successfully applied|"
        r"application confirmation|confirm(ing)? (receipt|your application)|can'?t wait to review",
        FLAGS)),
]

# Words that, earlier in the same sentence, turn an invitation or a rejection into a description
# of what might happen later. Checked only before the match, so "We'd like to schedule an
# interview if you're still interested" is still an invitation.
HYPOTHETICAL = re.compile(
    r"\b(?:if|should (?:you|your|we|there)|once|in the event|unless|whether|might|"
    r"successful (?:candidates?|applicants?)|(?:selected|shortlisted|qualified) (?:candidates?|applicants?)|"
    r"(?:candidates?|applicants?) (?:who|whose|that|selected)|only those|as soon as|"
    r"(?:will|we'?ll|we’ll) (?:carefully |then )?review|reviews? (?:all|each|every) (?:applications?|candidates?))\b",
    re.I)


def _sentence_before(text: str, pos: int) -> str:
    start = max(text.rfind(ch, 0, pos) for ch in ".!?\n")
    return text[start + 1:pos]


def _definite_match(rx: re.Pattern, text: str) -> re.Match | None:
    """The first match of rx that isn't hedged by a condition earlier in its sentence."""
    for m in rx.finditer(text):
        if not HYPOTHETICAL.search(_sentence_before(text, m.start())):
            return m
    return None


# ---------------- Company ----------------
#
# Every place an email can name the employer casts a weighted vote, and the company with the most
# support wins. One wrong source (an ATS vendor's domain, the location iCIMS puts where the company
# goes) is outvoted when the others agree, instead of winning because its regex ran first.
SENDER_NAME = 3  # "Kinaxis Inc. @ icims", "RBC Careers", "People & Culture at TELUS"
SUBJECT = 2      # "Thank you for applying to Shopify", "Data Analyst at Scotiabank"
BODY = 2         # "the Summer Intern position at Mackenzie Investments", "The Kinaxis Team"
TENANT = 2       # generac@myworkday.com, kinaxis+autoreply@talent.icims.com
DOMAIN = 1       # careers@rbc.com, only when the local part is a generic mailbox; weak, because an
                 # ATS or job board also sends from its own domain (no-reply@greenhouse.io)

FREE_MAIL = {"gmail", "googlemail", "outlook", "hotmail", "live", "yahoo", "icloud", "me", "aol", "proton",
             "protonmail"}

# Words that name a mailbox or a department, never an employer: "RBC Careers" -> "RBC",
# jobs-noreply@linkedin.com -> no tenant at all.
_MAILBOX = (r"no-?reply|do-?not-?reply|auto-?reply|reply|notifications?|notify|jobs?|careers?|carri[eè]res|"
            r"talent|acquisition|recruit(?:ing|ment|ers?)?|hiring|hr|people|culture|team|contact|info|hello")
MAILBOX_WORDS = re.compile(rf"\b(?:{_MAILBOX})\b", re.I)
MAILBOX_ONLY = re.compile(rf"(?:{_MAILBOX})+")  # a whole local part made of them: "contactpeople", "noreplyhr"

_CAP = r"[A-Z0-9](?:[\w&'’-]|\.(?=\w))*"
# A run of capitalised words, e.g. "Intact Financial Corporation", "Loblaw Companies Limited", "Remarcable, Inc."
COMPANY = rf"(?P<c>{_CAP}(?:,? (?:{_CAP}|&|of|de|du|and))*)"

# Phrases that name an employer in a subject or body. Keywords are case-insensitive; the company
# itself must be capitalised.
COMPANY_PHRASES = [re.compile(p) for p in (
    rf"\b(?i:at|with|chez) (?:(?i:our) )?{COMPANY}",                             # "role at Stripe", "with our Acme Ltd."
    rf"\b(?i:apply|applying|applied|application|sent|welcome) (?i:to) {COMPANY}",  # "Thank you for applying to Shopify"
    rf"\b(?i:interest in) (?:(?i:joining|working (?:at|for|with)|becoming an?) )?{COMPANY}",
    rf"\b(?i:assessment|interview|offer|update|message) (?i:for|from) {COMPANY}",  # "CodeSignal assessment for Coinbase"
    rf"\b[Yy]our\s+{COMPANY} (?:[Jj]ob |[Cc]o-op )?[Aa]pplication",            # "We received your Stripe Application"
    rf"{COMPANY} (?:[Rr]ecruit(?:ing|ment)|[Tt]alent [Aa]cquisition|[Hh]iring|[Cc]areers|HR|[Pp]eople) [Tt]eam",
    rf"\b(?i:the) {COMPANY} [Tt]eam\b",                                          # sign-off: "The Kinaxis Team"
    rf"^(?:Re: |Fwd?: )?{COMPANY}(?: Careers)? ?[-|:] ",                         # "Intuit | Update", "TD Careers: ..."
)]

TITLEISH = re.compile(r"\b(intern(ship)?|co-?op|developer|engineer|analyst|student|manager|associate|specialist|"
                      r"designer|scientist|coordinator|representative|consultant|technician|programmer|worker|"
                      r"crew|member|assistant|baker|cashier|lead|architect|administrator)\b", re.I)
# The job's location, which iCIMS puts where the company goes: "Thank you for applying at CA-ON-Greater Toronto Area"
LOCATION = re.compile(r"^[A-Z]{2}-[A-Z]{2}\b|, ?[A-Z]{2}$|\b(?i:greater [\w ]+ area|remote|hybrid|on-?site)\b")
_NOT_A_COMPANY = re.compile(r"\b(your|update|regarding|status|thank|thanks|application|applying|position|role|"
                            r"interview|invitation|next steps|assessment|offer|congratulations|hi|hello|dear|"
                            r"received|journey)\b", re.I)
_GENERIC = {"us", "our team", "the team", "you", "your", "this", "the company", "contact", "pour vous", "our", "the",
            "we", "a", "an", "inc", "ltd"}
# Job boards and ATS that mail you about *other* companies' jobs. Their own name is never the employer:
# "Indeed Apply <indeedapply@indeed.com>" sends "Indeed Application: Software Engineer co-op" and names no one else.
PLATFORM = re.compile(r"(?:linkedin|indeed|glassdoor|ziprecruiter|workday|greenhouse|lever|icims|ashby)"
                      r"(?:apply|jobs?|mail|notifications?|hq)?")


def _clean_company(s: str | None) -> str | None:
    """The company a candidate phrase names, or None when it's structurally something else."""
    if not s:
        return None
    s = re.split(r"\s+[-–—]\s+| \(|!|\?|, (?:and|we|our)\b", s.strip())[0]
    if _NOT_A_COMPANY.search(s):
        return None
    s = re.sub(r"[@<>\"]", " ", s)
    s = MAILBOX_WORDS.sub(" ", s)  # "RBC Careers" -> "RBC", "Contact People" -> ""
    s = re.sub(r"\s+", " ", s).strip(" .,:;-'\"|&")
    if len(s) < 2 or not re.search(r"[A-Za-z]", s) or s.lower() in _GENERIC or PLATFORM.fullmatch(_company_key(s)):
        return None
    if LOCATION.search(s) or TITLEISH.search(s):  # "applying to Software Development Intern" names a role
        return None
    return s[:80]


def _company_key(name: str | None) -> str:
    """Compare companies without case, suffixes or spaces: "Mackenzie Investments" == "mackenzieinvestments"."""
    return db.norm_company(name).replace(" ", "")


def _spell(word: str) -> str:
    """Write a company known only from an address: rbc -> RBC, generac -> Generac,
    Atlantic-Packaging-Products-Ltd -> Atlantic Packaging Products Ltd (its own casing is kept)."""
    words = [w for w in re.split(r"[-_]+", word) if w]
    if len(words) > 1:
        return " ".join(w if w != w.lower() else w.capitalize() for w in words)
    return word.upper() if len(word) <= 4 else word if word != word.lower() else word.capitalize()


def _company_in_display_name(name: str) -> str:
    """'Kinaxis Inc. @ icims' -> 'Kinaxis Inc.', 'Stripe via Greenhouse' -> 'Stripe',
    'People & Culture at TELUS' -> 'TELUS', 'Contact People | Pour vous Notification' -> 'Contact People'."""
    name = re.split(r"\s+(?:@|via)\s+", name, maxsplit=1)[0]
    name = re.split(r"\s+at\s+", name)[-1]
    return name.split("|")[0]


def _is_person(display: str, local: str) -> bool:
    """A recruiter writing from their own mailbox (jane.doe@, jane_doe@, 'Jane Doe <jdoe@...>'): their name
    says nothing about the employer. A company tenant looks different: generac@, kinaxis+autoreply@."""
    first_last = re.fullmatch(r"([a-z]+)[._]([a-z]+)", local)
    if first_last and not (MAILBOX_ONLY.fullmatch(first_last[1]) or MAILBOX_ONLY.fullmatch(first_last[2])):
        return True
    words = db.norm_company(display).split()
    return len(words) in (2, 3) and local in {words[0], words[0][0] + words[-1]}


def _sender_candidates(sender: str) -> list[tuple[str, str, int]]:
    """(source, company, weight) from the From header: the display name, then the tenant or the domain."""
    name, addr = parseaddr(sender or "")
    raw_local, _, domain = addr.partition("@")
    local, domain = raw_local.lower(), domain.lower()
    labels = domain.split(".")
    if len(labels) >= 3 and labels[-2] in {"co", "com"}:  # careers@rbc.co.uk
        labels = labels[:-1]
    core = labels[-2] if len(labels) >= 2 else labels[0]
    if not core or core in FREE_MAIL:
        return []  # a personal address: neither the name nor the address says who the employer is
    display = _company_in_display_name(name)
    if _is_person(display, local):
        return [("sender domain", _spell(core), DOMAIN)]
    found = [("sender name", display, SENDER_NAME)]
    tenant = re.split(r"[+.]", raw_local)[0]
    if tenant and not MAILBOX_ONLY.fullmatch(re.sub(r"[-_]", "", tenant.lower())):
        # generac@myworkday.com: the local part names the employer, so the domain is a shared host
        found.append(("sender address", _spell(tenant), TENANT))
    else:
        found.append(("sender domain", _spell(core), DOMAIN))
    return found


def extract_company(subject: str, body: str, sender: str) -> str | None:
    """The company with the most support across the subject, body and sender.

    Each source counts a company once. Ties go to the company named first, and the name is spelled
    the way it was first written: subject and body before the display name, then the bare address.
    """
    candidates = []
    for source, text, weight in (("subject", subject, SUBJECT), ("body", body[:3000], BODY)):
        for rx in COMPANY_PHRASES:
            candidates += [(source, m["c"], weight) for m in rx.finditer(text)]
    candidates += _sender_candidates(sender)

    support: dict[str, int] = {}
    spelling: dict[str, str] = {}
    counted: set[tuple[str, str]] = set()
    for source, raw, weight in candidates:
        name = _clean_company(raw)
        key = _company_key(name)
        if not key or (source, key) in counted:
            continue
        counted.add((source, key))
        support[key] = support.get(key, 0) + weight
        spelling.setdefault(key, name)
    if not support:
        return None
    return spelling[max(support, key=support.get)]


# ---------------- Title ----------------

_SENTENCE = r"(?:[^.!?\n]|\.(?=\w))"  # stays inside one sentence; "Node.js" keeps its dot
_T = rf"(?P<t>[A-Z0-9]{_SENTENCE}*?)"  # titles are capitalised, which skips "for applying for the ..."
_END = r"(?= (?i:at|with|chez) |[!?]|\.(?!\w)|$)"

# (pattern, marked). A marked phrase calls itself a role ("the X position", "job: X"), so it counts
# even without a role noun; the others only count when the phrase contains one (TITLEISH).
TITLE_PATTERNS = [(re.compile(p, re.M), marked) for p, marked in (
    # "for the Data Analyst position", "your interest in the Co-op Student - Term 1 position"
    (rf"\b(?i:for|to|in) (?i:the |our |this )?{_T} (?i:position|role|job)\b", True),
    # "Thanks for starting your application for job: Summer Intern 2027", "the position of Software Developer at"
    (rf"\b(?i:job|role|position|requisition)(?: ?:| (?i:of)) {_T}{_END}", True),
    # "We've received your application! Student, API Developer - JR00127091"
    (rf"(?i:received your application)!? (?i:for )?{_T} - (?:JR|R_)\w+", True),
    # "Indeed Application: Software Engineer co-op", "Application: Data Analyst"
    (rf"^(?:\w+ )?(?i:application): {_T}$", True),
    # "Application Status for JR00127091 - Student, API Developer (Winter 2027)"
    (rf"^(?i:application (?:status|update) for) {_T}$", False),
    # "Software Developer Intern (AI Services) 4 months – Fall 2026 Application Update"
    (rf"^{_T} (?i:application update)$", False),
    # "Your application for Software Engineer co-op is on its way", "applying to the AI Intern at TMX!"
    (rf"\b(?i:applying|applied|application) (?i:to|for) (?i:the |our )?{_T}{_END}", False),
)]


def _clean_title(s: str | None) -> str | None:
    if not s:
        return None
    s = re.sub(r"\s+", " ", s.replace("*", "")).strip(" .,:;-'\"")
    s = re.sub(r"^(?:job|position|role|requisition):\s*", "", s, flags=re.I)  # "application for job: Summer Intern"
    s = re.sub(r"\s*(?:-\s*)?(?:Preferred Candidate/)?(?:JR\d+|R_\d+)$", "", s).strip(" -/")
    s = re.sub(r"^(?:JR|R_)\d+\s+|\s*\(Fill Date:[^)]*\)|\s+-\s+\d+$", "", s).strip(" -")
    # A trailing reference number: "(reference code 136083)", "(Req 4411)", "(136083)"; "(AI/ML)" stays
    s = re.sub(r"\s*\((?:(?:reference|ref|req|requisition|job)\b[^)]*|#?\d{4,})\)$", "", s, flags=re.I)
    # "Software Engineer co-op is on its way", "Data Analyst position"
    s = re.sub(r"\s+(?:is on (?:its|the) way|(?:has been|was|is being) (?:received|submitted|sent|reviewed)|"
               r"position|role)$", "", s, flags=re.I)
    if len(s) < 3 or len(s) > 110 or s.lower() in {"position", "role", "job", "opportunity", "application"}:
        return None
    if re.search(r"\b(your|we|thank|hello|dear)\b", s, re.I):
        return None
    return s


def extract_title(subject: str, body: str) -> str | None:
    """The first role-like phrase: subject before body, one with a role noun before one without."""
    found = []
    for text in (subject, body[:2000]):
        for rx, marked in TITLE_PATTERNS:
            for m in rx.finditer(text):
                title = _clean_title(m["t"])
                if title:
                    found.append((title, marked))
    with_role_noun = [t for t, _ in found if TITLEISH.search(t)]
    marked = [t for t, is_marked in found if is_marked]
    return (with_role_noun or marked or [None])[0]


def extract_company_title(subject: str, body: str, sender: str) -> tuple[str | None, str | None]:
    subject, body = (subject or "").strip(), body or ""
    return extract_company(subject, body, sender), extract_title(subject, body)


def normalise_text(text: str | None) -> str:
    """Make mail text read the way it looks. Non-breaking spaces become spaces and CRLF becomes LF.
    A line break with a space beside it is the sender's hard wrap ("each candidate \n carefully"),
    so it joins the sentence again; a bare line break or a blank line still ends one."""
    text = (text or "").replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]*\n[ \t]*\n\s*", "\n\n", text)
    return re.sub(r"(?<!\n)(?: +\n *| *\n +)(?!\n)", " ", text)


def classify(subject: str, body: str, sender: str = "") -> Classification | None:
    subject, body = normalise_text(subject).strip(), normalise_text(body)
    text = f"{subject}\n{body}"
    head = f"{subject}\n{body[:600]}"
    if NOISE.search(head) and not re.search(r"your application|thank(s| you) for applying|unfortunately|interview", head, re.I):
        return None
    for status, rx in RULES:
        m = rx.search(text) if status == "applied" else _definite_match(rx, text)
        if not m:
            continue
        company, title = extract_company_title(subject, body, sender)
        return Classification(status=status, company=company, title=title, reason=m.group(0)[:80])
    return None

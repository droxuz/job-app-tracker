"""Rule-based classifier for job-application emails.

Rules are plain regexes so you can read and tweak them. Order matters: a
rejection often mentions "interview" or "offer" ("we're unable to extend an
offer"), so rejections are checked first. Interview/assessment rules look for
an actual invitation, because confirmation emails often describe the whole
process ("Apply -> Assessment -> Interview"). For the same reason a phrase only counts when
nothing earlier in its sentence makes it a maybe: "If we think you might be a good fit, we'll
contact you to set up an interview" is a confirmation, not an invitation.

The patterns were tuned on real ATS mail (Workday, iCIMS, Greenhouse, Ashby,
Dayforce, SuccessFactors, Oracle, ADP, Paradox, Indeed). Add a test case in
tests/test_classify.py when you find one it gets wrong.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from email.utils import parseaddr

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


ATS_DOMAINS = (
    "greenhouse.io", "greenhouse-mail.io", "lever.co", "myworkday.com", "workday.com", "myworkdayjobs.com",
    "smartrecruiters.com", "icims.com", "ashbyhq.com", "jobvite.com", "successfactors.com", "sapsf.com",
    "taleo.net", "bamboohr.com", "workablemail.com", "workable.com", "recruitee.com", "jazzhr.com", "breezy.hr",
    "linkedin.com", "indeed.com", "dayforce.com", "dayforcehcm.com", "ultipro.com", "oraclecloud.com",
    "avature.net", "eightfold.ai", "phenompeople.com", "gem.com", "adp.com", "paradox.ai", "knockri.com",
    "hackerrankforwork.com", "hackerrank.com", "codesignal.com", "hirevue.com", "gmail.com", "outlook.com",
)
# ATS where the sender's local part names the employer (sunlife@myworkday.com, kinaxis+autoreply@talent.icims.com)
TENANT_ATS = ("myworkday.com", "icims.com", "successfactors.com", "adp.com")

_CAP = r"[A-Z0-9](?:[\w&'’-]|\.(?=\w))*"
# A run of capitalised words, e.g. "Intact Financial Corporation", "Loblaw Companies Limited", "Remarcable, Inc."
COMPANY = rf"(?P<c>{_CAP}(?:,? (?:{_CAP}|&|of|de|du|and))*)"
TITLEISH = re.compile(r"\b(intern(ship)?|co-?op|developer|engineer|analyst|student|manager|associate|specialist|"
                      r"designer|scientist|coordinator|representative|consultant|technician|programmer|worker|"
                      r"crew|member|assistant|baker|cashier|lead|architect|administrator)\b", re.I)

SUBJECT_COMPANY = [
    (r"your application was sent to (?P<c>.+?)$", re.I),                                   # LinkedIn Easy Apply
    (r"(?:your )?application (?:to|for) (?P<t>.+?) at (?P<c>.+?)\.?$", re.I),               # SOTI, telMAX
    (r"application (?:from|with) (?P<c>.+?)(?: - (?P<t>.+))?$", re.I),                     # Indeed, iCIMS
    (r"thank(?:s| you) for (?:applying|your application) (?:to|at|with) (?P<c>.+?)!?$", re.I),
    (r"thank(?:s| you) for your interest in (?P<c>.+?)!?$", re.I),
    (rf"(?:received|on|for) your {COMPANY} (?:[Jj]ob |[Cc]o-op )?[Aa]pplication", 0),        # Stripe, Loblaw, TMX
    (rf"\bYour {COMPANY} (?:[Jj]ob |[Cc]o-op )?[Aa]pplication", 0),
    (rf"journey with {COMPANY}", 0),
    (r"(?:interview|assessment|offer)\b[^|:]*? (?:with|at|from) (?P<c>.+?)$", re.I),
    (rf"^(?:Re: |Fwd?: )?{COMPANY}(?: Careers)? ?[-|:] ", 0),                               # "Intuit | Update", "TD Careers: ..."
]

BODY_COMPANY = [
    rf"(?:position|role|opportunity|opportunities|job|application)\b[^.\n]{{0,140}}? (?:at|with|chez) {COMPANY}",
    rf"interest in (?:joining |working (?:at|for|with) |becoming an? )?{COMPANY}",
    rf"{COMPANY} (?:[Rr]ecruiting|[Tt]alent [Aa]cquisition|[Hh]iring|[Rr]ecruitment) [Tt]eam",
    rf"sent by the HR team at {COMPANY}",
]

TITLE_PATTERNS = [  # the first four only look at the subject
    r"^application (?:status|update) for (?:JR\d+ - )?(?P<t>.+?)(?: - JR\d+)?$",
    r"^thank(?:s| you) for applying (?:to|for) (?:the )?(?P<t>.+?)(?: position| role)?!?$",
    r"received your application!? (?:for )?(?P<t>.+?) - (?:JR|R_)\w+",
    r"^(?P<t>.+?) application update$",
    r"(?:your )?application (?:for|to) (?:the )?(?P<t>.+?) (?:position |role )?at ",
    r"applying (?:to|for) (?:our |the )?(?:role of |position of )?(?P<t>.+?)(?: role| position)? (?:at|with) ",
    r"interest in (?:the|our) (?P<t>.+?) (?:role|position)",
    r"applying (?:to|for) (?:our |the )(?P<t>.+?) (?:position|role)\b",
    r"for the (?:role of )?(?P<t>.+?) (?:position|role|job)\b",
    r"(?:co-?op )?role: (?P<t>[^\n]+?)\.(?: |$)",
    r"job application for (?P<t>.+?)(?: - \d+)?(?:\.|$)",
    r"application for (?:the )?(?P<t>.+?)(?: - (?:JR|R_)?\d+)?(?:\.|$)",
]

_STRIP_COMPANY = re.compile(
    r"\b(recruiting|recruitment|careers?|carri[eè]res|talent( acquisition)?|hiring( team)?|hr|people|"
    r"jobs|notifications?|no-?reply|do-?not-?reply|donotreply|autoreply|team|icims|workday|"
    r"workdaynotifications|slfworkdaynotifications|via (greenhouse|lever|workday|linkedin))\b|[@<>\"]", re.I)
_GENERIC = {"us", "our team", "the team", "you", "your", "this", "the company", "linkedin", "indeed", "workday",
            "greenhouse", "lever", "contact", "pour vous", "our", "the", "we", "a", "an", "inc", "ltd"}


def _clean_company(s: str | None) -> str | None:
    if not s:
        return None
    s = re.split(r"\s+[-–—]\s+| \(|!|\?|, (?:and|we|our)\b", s.strip())[0]
    s = _STRIP_COMPANY.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" .,:;-'\"|&")
    if re.search(r"\b(your|update|regarding|status|thank|thanks|application|applying|position|role|interview|"
                 r"invitation|next steps|assessment|offer|congratulations|hi|hello|dear|received|journey)\b", s, re.I):
        return None
    if TITLEISH.search(s):  # "Thank you for applying to Software Development Intern" names a role, not a company
        return None
    if len(s) < 2 or s.lower() in _GENERIC:
        return None
    return s[:80]


def _clean_title(s: str | None) -> str | None:
    if not s:
        return None
    s = re.sub(r"\s+", " ", s.replace("*", "")).strip(" .,:;-'\"")
    s = re.sub(r"^(the|a|an|our)\s+", "", s, flags=re.I)
    s = re.sub(r"\s*(?:-\s*)?(?:Preferred Candidate/)?(?:JR\d+|R_\d+)$", "", s).strip(" -/")
    s = re.sub(r"^(?:JR|R_)\d+\s+|\s*\(Fill Date:[^)]*\)", "", s).strip(" -")
    # "Your application for Software Engineer co-op is on its way"
    s = re.sub(r"\s+(?:is on (?:its|the) way|(?:has been|was|is being) (?:received|submitted|sent|reviewed))$", "",
               s, flags=re.I)
    if len(s) < 3 or len(s) > 110 or s.lower() in {"position", "role", "job", "opportunity", "application"}:
        return None
    if re.search(r"\b(your|we|thank|hello|dear)\b", s, re.I):
        return None
    return s


def company_from_sender(sender: str) -> str | None:
    name, addr = parseaddr(sender or "")
    local, _, domain = addr.lower().partition("@")
    if name and " at " in name:                                   # "People & Culture at TELUS"
        name = name.rsplit(" at ", 1)[1]
    if name and re.search(r"contact|notification|do.?not.?reply|pour vous|^alex ", name, re.I):
        name = ""                                                 # display name says nothing about the employer
    if name:
        cleaned = _clean_company(name)
        if cleaned and not any(d.split(".")[0] in cleaned.lower() for d in ATS_DOMAINS):
            return cleaned
    if any(domain == d or domain.endswith("." + d) for d in TENANT_ATS):
        tenant = re.split(r"[+.]", local)[0]
        tenant = re.sub(r"(hr|careers|recruit\w*|notifications?)$", "", tenant)
        if len(tenant) >= 2 and tenant not in {"no", "noreply", "notify", "donotreply"}:
            return tenant.upper() if len(tenant) <= 4 else tenant.capitalize()
    if domain and not any(domain == d or domain.endswith("." + d) for d in ATS_DOMAINS):
        parts = domain.split(".")
        core = parts[-3] if len(parts) >= 3 and parts[-2] in {"co", "com"} and len(parts[-1]) == 2 else parts[-2] if len(parts) >= 2 else parts[0]
        return core.upper() if len(core) <= 4 else core.capitalize()
    return None


def extract_company_title(subject: str, body: str, sender: str) -> tuple[str | None, str | None]:
    subject = (subject or "").strip()
    body = body or ""
    company = title = None
    for pat, flags in SUBJECT_COMPANY:
        m = re.search(pat, subject, flags)
        if not m:
            continue
        g = m.groupdict()
        if g.get("t") and not title:
            title = _clean_title(g["t"])
        company = _clean_company(g.get("c"))
        if company:
            break
    if not company:
        for pat in BODY_COMPANY:
            for m in re.finditer(pat, body[:3000]):
                company = _clean_company(m.group("c"))
                if company:
                    break
            if company:
                break
    if not company:
        company = company_from_sender(sender)
    if not title:
        for i, pat in enumerate(TITLE_PATTERNS):
            src = subject if i < 4 else f"{subject}\n{body[:2000]}"
            m = re.search(pat, src, re.I | re.M)
            if m:
                title = _clean_title(m.group("t"))
                if title and i == 1 and not TITLEISH.search(title):  # "Thank you for applying to Shopify"
                    title = None
                if title:
                    break
    return company, title


def classify(subject: str, body: str, sender: str = "") -> Classification | None:
    body = body or ""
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

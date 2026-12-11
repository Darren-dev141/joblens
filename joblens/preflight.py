"""ATS Pre-Flight: evaluate a posting against a configurable hard-stop policy *before* any apply step.

Verdicts: PASS, HARD_STOP (do not apply automatically), MANUAL_REVIEW (a human decides).
Every verdict lists the exact rules that triggered, with the text that triggered them.
Text rules are heuristics over the posting text; they flag, a human owns the call.
"""
import copy
import json
import re
import urllib.parse

from .receipts import sha256_text, _canonical

PASS, HARD_STOP, MANUAL_REVIEW = "PASS", "HARD_STOP", "MANUAL_REVIEW"

DEFAULT_POLICY = {
    "block_clearance": True,
    "max_min_years_experience": 5,          # None disables; stop when a *required* minimum exceeds this
    "block_false_attestations": True,
    "attestations_ok": [],                   # attestation labels you can truthfully make
    "require_reference_contacts_stop": True,
    "allowed_work_modes": [],               # [] = any; else subset of remote/hybrid/onsite
    "blocked_ats": [],
    "ats_routes": {                          # ATS -> apply lane
        "greenhouse": "browser_wave", "lever": "browser_wave", "ashby": "browser_wave",
        "workday": "manual", "icims": "manual", "custom": "manual"},
}

ATS_HOSTS = (("greenhouse.io", "greenhouse"), ("lever.co", "lever"), ("ashbyhq.com", "ashby"),
             ("myworkdayjobs.com", "workday"), ("workday.com", "workday"), ("icims.com", "icims"))

_NEGATED_CLEARANCE = re.compile(r"\b(no|not|without)\b[^.\n]{0,25}\bclearance\b", re.I)
_CLEARANCE = re.compile(
    r"security clearance|secret clearance|top[- ]secret|\bts/sci\b|public trust|\bpolygraph\b|"
    r"\bactive (?:dod |u\.?s\.? )?clearance|clearance (?:is )?required|\bdod clearance\b|\bability to obtain (?:a )?clearance", re.I)
_RANGE = r"(?:\s*(?:-|–|to)\s*\d{1,2}\s*\+?)?"
_YEARS_PATTERNS = (
    # "5+ years of professional software experience", "3-5 years' relevant experience"
    re.compile(r"(?<![\d–-])(\d{1,2})\s*\+?" + _RANGE + r"\s*(?:years?|yrs?)\b(?:\s+of)?[^.\n]{0,50}?\bexperience", re.I),
    re.compile(r"(?:minimum(?: of)?|at least|min\.?)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", re.I),
    # "6+ years in combined hardware/software verification", "4 years of Python" (no 'experience' needed)
    re.compile(r"(?<![\d–-])(\d{1,2})\s*\+" + _RANGE + r"\s*(?:years?|yrs?)\b", re.I),
    re.compile(r"(?<![\d–-])(\d{1,2})" + _RANGE + r"\s*(?:years?|yrs?)\s+(?:of|in|working|with|as|building|managing|leading|developing|designing|using)\b", re.I),
)
# "10+ years in business", "for over 20 years", "18 years of age": about the company or a person, not the candidate
_NOT_CANDIDATE_YEARS = re.compile(
    r"(?:years?|yrs?)\s+(?:in\s+business|of\s+(?:age|history|operations?|innovation|growth|success|service|leadership|combined)\b|old|ago|since)|"
    r"\b(?:founded|since|for\s+(?:over|more\s+than|nearly|almost)|in\s+the\s+last|over\s+the\s+(?:last|past)|"
    r"anniversary|history\s+of\s+(?:over|more))\b", re.I)
_SOFT = re.compile(r"preferred|preferably|prefer\b|nice[- ]to[- ]have|a plus|bonus|desired?|desirable|ideally|beneficial|"
                   r"helpful|not (?:required|necessary|needed)|optional|an advantage|advantageous|is a plus|extra credit", re.I)
_ATTEST = (
    ("attests_license", re.compile(r"(?:attest|certify)[^.\n]{0,40}\b(?:licen[sc]e|licensed|certified|certification)\b", re.I)),
    ("attests_citizenship", re.compile(r"(?:attest|certify|affirm)[^.\n]{0,40}\b(?:citizen|citizenship|work authorization)\b", re.I)),
    ("attests_clearance", re.compile(r"(?:attest|certify|affirm)[^.\n]{0,40}\bclearance\b", re.I)),
    ("attests_credential", re.compile(r"(?:attest|certify|affirm)[^.\n]{0,40}\b(?:you (?:hold|possess)|degree|credential)\b", re.I)),
)
_REFERENCES = re.compile(
    r"references?[^.\n]{0,40}\b(?:contact|phone|e-?mail|telephone)\b|"
    r"\b(?:provide|submit|include|list)[^.\n]{0,30}\b(?:\d+|two|three|four)\b[^.\n]{0,20}\breferences?\b|"
    r"\b(?:professional|employment) references? (?:with|including) ", re.I)


def load_policy(source=None, **overrides):
    """Merge defaults <- file path or dict <- keyword overrides. Unknown keys are rejected."""
    policy = copy.deepcopy(DEFAULT_POLICY)
    if isinstance(source, str):
        with open(source, encoding="utf-8") as f:
            source = json.load(f)
    for layer in (source or {}, overrides):
        for k, v in layer.items():
            if k not in DEFAULT_POLICY:
                raise ValueError(f"unknown policy key {k!r}")
            if k == "ats_routes":
                policy[k].update(v)
            elif v is not None or k == "max_min_years_experience":
                policy[k] = v
    return policy


def detect_ats(url, text=""):
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    for suffix, name in ATS_HOSTS:
        if host == suffix or host.endswith("." + suffix):
            return name
    return "custom"


def detect_work_mode(text, explicit=None):
    if explicit:
        return explicit.lower()
    for chunk in ((text or "")[:1500], text or ""):
        low = chunk.lower()
        for mode, pat in (("hybrid", r"\bhybrid\b"), ("onsite", r"\bon[- ]?site\b|\bin[- ]office\b|\bin[- ]person\b"),
                          ("remote", r"\bremote\b|\bwork from home\b")):
            if re.search(pat, low):
                return mode
    return None


_SOFT_SECTION = re.compile(r"preferred|nice[- ]to[- ]have|bonus|a plus|what we value|great to have|extra credit|desired|"
                           r"not required|added bonus|what makes you stand out", re.I)
_HEADING_LINE = re.compile(r"^(?:#{1,6}\s+\S.*|[A-Za-z][^.!?\n]{2,60}:)$")


def _in_soft_section(text, pos):
    """True when the nearest heading above `pos` is a preferred / nice-to-have / 'what we value' heading."""
    for line in reversed(text[:pos].split("\n")[:-1]):
        line = line.strip()
        if _HEADING_LINE.match(line):
            return bool(_SOFT_SECTION.search(line))
    return False


def _sentence(text, start, end):
    """The line (or, for long flattened text, the sentence) containing text[start:end]."""
    ls = text.rfind("\n", 0, start) + 1
    le = text.find("\n", end)
    le = len(text) if le < 0 else le
    line = text[ls:le]
    if len(line) <= 400:
        return line
    a = max((text.rfind(d, ls, start) for d in (". ", "! ", "? ")), default=-1)
    a = ls if a < 0 else a + 2
    b = min([i for i in (text.find(d, end, le) for d in (". ", "! ", "? ")) if i >= 0] or [le])
    return text[a:b + 1]


def min_years_required(text):
    """Largest *required* minimum years of experience mentioned; (years, snippet) or (None, None).
    Ignores preferred/optional phrasing and years that describe the company or a person's age."""
    best = (None, None)
    for pat in _YEARS_PATTERNS:
        for m in pat.finditer(text or ""):
            sent = _sentence(text, m.start(), m.end())
            ls = text.rfind("\n", 0, m.start()) + 1  # soft wording on a neighbouring bullet must not count
            le = text.find("\n", m.end())
            near = text[max(ls, m.start() - 60):min(len(text) if le < 0 else le, m.end() + 40)]
            if _SOFT.search(near) or _in_soft_section(text, m.start()) or _NOT_CANDIDATE_YEARS.search(sent[max(0, sent.find(m.group(0)) - 40):sent.find(m.group(0)) + len(m.group(0)) + 40]):
                continue
            lower = int(m.group(1))
            if best[0] is None or lower > best[0]:
                best = (lower, m.group(0).strip())
    return best


def clearance_hits(text):
    """[(snippet, optional)] for each clearance mention; optional=True when its sentence says
    preferred / beneficial / not required / no clearance needed."""
    hits = []
    for m in _CLEARANCE.finditer(text or ""):
        sent = _sentence(text, m.start(), m.end())
        optional = bool(_SOFT.search(sent) or _NEGATED_CLEARANCE.search(sent) or _in_soft_section(text, m.start()))
        hits.append((m.group(0), optional))
    return hits


def evaluate(url, text, policy=None, title=None, work_mode=None):
    """Return the structured verdict for one posting. Pure function: no I/O."""
    policy = policy or load_policy()
    text = text or ""
    reasons = []

    def add(rule, severity, detail, evidence=None):
        reasons.append({"rule": rule, "severity": severity, "detail": detail, "evidence": evidence})

    ats = detect_ats(url, text)
    route = policy["ats_routes"].get(ats) or policy["ats_routes"].get("custom") or "manual"
    if ats in policy["blocked_ats"]:
        add("blocked_ats", HARD_STOP, f"ATS {ats} is blocked by policy")
    mode = detect_work_mode(text, work_mode)

    if len(text.strip()) < 100:
        add("no_posting_text", MANUAL_REVIEW, "too little posting text to evaluate text rules")
    else:
        if policy["block_clearance"]:
            hits = clearance_hits(text)
            required = [h for h in hits if not h[1]]
            if required:
                add("clearance", HARD_STOP, "posting mentions a security clearance requirement", required[0][0])
            elif hits:
                add("clearance_optional", "INFO", "clearance mentioned only as preferred / not required (not a stop)", hits[0][0])
        cap = policy["max_min_years_experience"]
        years, snip = min_years_required(text)
        if cap is not None and years is not None and years > cap:
            add("min_years_experience", HARD_STOP, f"requires {years}+ years; policy max is {cap}", snip)
        if policy["block_false_attestations"]:
            hits = [(label, m) for label, pat in _ATTEST for m in [pat.search(text)] if m]
            if len(hits) > 1:  # the generic credential pattern only counts when no specific one matched
                hits = [h for h in hits if h[0] != "attests_credential"]
            for label, m in hits:
                if label not in policy["attestations_ok"]:
                    add("attestation", HARD_STOP, f"{label}: apply flow asks you to attest to a credential or status", m.group(0))
        if policy["require_reference_contacts_stop"]:
            m = _REFERENCES.search(text)
            if m:
                add("reference_contacts", HARD_STOP, "apply flow asks for references' contact details (needs a human and consent from third parties)", m.group(0))

    allowed = [x.lower() for x in policy["allowed_work_modes"]]
    if allowed:
        if mode is None:
            add("work_mode_unknown", MANUAL_REVIEW, f"work mode not stated; policy allows {allowed}")
        elif mode not in allowed:
            add("work_mode", HARD_STOP, f"work mode {mode} not in allowed {allowed}")

    verdict = PASS
    if any(r["severity"] == MANUAL_REVIEW for r in reasons):
        verdict = MANUAL_REVIEW
    if any(r["severity"] == HARD_STOP for r in reasons):
        verdict = HARD_STOP
    return {"verdict": verdict, "reasons": reasons, "ats": ats,
            "route": "none" if verdict == HARD_STOP else ("manual" if verdict == MANUAL_REVIEW else route),
            "work_mode": mode, "title": title, "policy_sha256": sha256_text(_canonical(policy))}


def run(url, text, *, receipts=None, policy=None, title=None, work_mode=None, now=None):
    """Evaluate and (optionally) append a hash-chained receipt. Returns (result, receipt|None)."""
    result = evaluate(url, text, policy=policy, title=title, work_mode=work_mode)
    receipt = None
    if receipts is not None:
        receipt = receipts.append(
            url=url, status=result["verdict"], source="preflight",
            reason="; ".join(f"{r['rule']}={r['severity']}" for r in result["reasons"]) or "no rules triggered",
            content_hash=sha256_text(text) if text else None, title=title, now=now)
    return result, receipt

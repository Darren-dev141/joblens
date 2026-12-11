"""Per-requirement coverage scorer: transparent, no black box.

A posting's requirements are split into lines; each line is judged `matched`,
`partial` or `missing` against a candidate profile, and the overall 0..100 score
is just the weighted average of those judgements. Every number can be traced to a
requirement line and the terms that did or did not match.

Profile JSON (all keys optional):
  {"skills": ["python", "sql"], "tools": ["docker"], "domains": ["healthcare"],
   "years_experience": 4, "years": {"python": 4}, "aliases": {"postgres": ["postgresql"]}}
"""
import json
import re

MATCHED, PARTIAL, MISSING = "matched", "partial", "missing"
VALUE = {MATCHED: 1.0, PARTIAL: 0.5, MISSING: 0.0}
WEIGHT = {"required": 1.0, "preferred": 0.5}

# Common technology / skill vocabulary used to recognise *what a requirement asks for*.
VOCAB = {
    "python", "java", "javascript", "typescript", "go", "golang", "rust", "c++", "c#", "ruby", "php", "scala",
    "kotlin", "swift", "sql", "nosql", "postgresql", "mysql", "sqlite", "mongodb", "redis", "kafka", "spark",
    "airflow", "dbt", "snowflake", "bigquery", "aws", "azure", "gcp", "docker", "kubernetes", "terraform",
    "linux", "git", "react", "vue", "angular", "node.js", "django", "flask", "fastapi", "rest", "graphql",
    "api", "apis", "etl", "ci/cd", "machine learning", "data engineering", "data analysis", "statistics",
    "tableau", "power bi", "excel", "pandas", "numpy", "pytorch", "tensorflow", "llm", "agile", "scrum",
    "testing", "pytest", "html", "css", "bash", "microservices", "security", "devops", "sre",
}
ALIASES = {"postgres": "postgresql", "js": "javascript", "ts": "typescript", "k8s": "kubernetes",
           "golang": "go", "node": "node.js", "nodejs": "node.js", "ml": "machine learning",
           "amazon web services": "aws", "google cloud": "gcp", "rest api": "rest", "restful": "rest"}
STOP = set("a an and or the to of in on for with we you your our is are be will as at by from that this have has "
           "experience ability strong knowledge understanding working proficiency skills required requirements "
           "years year plus using use including etc".split())
_Q = r"(?:'|’)?"
_REQ_HEAD = re.compile(
    r"requirements?|qualifications?|what you" + _Q + r"ll need|what you(?: should| must)? (?:have|bring)|what you" + _Q +
    r"ll bring|must[- ]have|you have|you bring|about you|who you (?:are|might be)|what we" + _Q + r"re looking for|"
    r"what we (?:look for|require|expect|need)|we" + _Q + r"re looking for|we are looking for|requisite skills|your (?:background|expertise|skills|experience)|"
    r"(?:you may be|you" + _Q + r"d be) a (?:good )?fit if|love to hear from you if you|ideal candidate|"
    r"skills (?:&|and) experience|basic qualifications?|minimum qualifications?", re.I)
_PREF_HEAD = re.compile(
    r"preferred|prefer(?:ably)?\b|nice[- ]to[- ]have|bonus|a plus|desired?|desirable|extra credit|not required|"
    r"added bonus|great to have|what we value|what makes you stand out|beneficial|not necessary", re.I)
# Headings that name requirements even when they also contain a stop word ("You might thrive in this role if you:").
_REQ_FIRST = re.compile(r"thrive|good fit|great fit|a fit if|looking for|qualification|requirement|you bring", re.I)
_STOP_HEAD = re.compile(
    r"responsibilit|what you" + _Q + r"ll (?:do|be doing)|what you will do|in this role|the role\b|role description|"
    r"about (?:us|the|our|this)|team description|who we are|benefits|perks|compensation|salary|pay (?:transparency|range)|"
    r"equal (?:employment )?opportunit|\beeo\b|voluntary|self[- ]identif|apply for this job|how to apply|to apply|"
    r"logistics|how we" + _Q + r"re different|come work with us|life at|offer deadline|final note|durable skills|"
    r"(?:impact|difference) you will make|typical day|your location|available locations|some examples|technologies we use|"
    r"community you will join|why join|what we offer|our (?:commitment|mission|values)|accessib|privacy|take care of you|"
    r"overview|additional information|optional assignment|legal|disclaimer|demographic|application (?:process|questions)", re.I)
# Lines that are never candidate requirements, wherever they appear.
_NOISE = re.compile(
    r"pay (?:range|transparency|band)|base (?:salary|pay)|salary range|annual (?:base )?salary|total compensation|"
    r"equal (?:employment )?opportunit|\beeo\b|voluntary|self[- ]identif|demographic|gender|ethnicity|veteran|disabilit|"
    r"indicates a required field|arbitration|written demand|i understand and agree|are you a person of|"
    r"reasonable accommodation|privacy (?:notice|policy)|export[- ]controlled|\bsponsorship\b|"
    r"must (?:reside|live|work from)|willing to relocate|work from the (?:state|city)|if you are applying for|"
    r"if the posting is specified|please (?:note|describe|indicate|select)|we (?:welcome|encourage) (?:interest|applicants|you)|"
    r"offer amounts|final offer|individual pay is determined|generated by|salary and", re.I)
_BLURB_START = re.compile(r"^(?:we(?:'|’)re|we are|we have|our |at [A-Z]|every day|as part of|you(?:'|’)ll |you will |your role)", re.I)
_REQ_CUE = re.compile(
    r"\b(?:experience|proficien|knowledge|familiar|skills?|ability|degree|bachelor|master|ph\.?d|certif|fluen|expertise|"
    r"background|understanding|must|required|years?)\b", re.I)
# "Apply for this job" is only a section stop (a Lever page has it as a button above the posting body).
_HARD_STOP_LINE = re.compile(r"^#*\s*(?:voluntary self|u\.s\. equal employment)", re.I)
_YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:(?:-|–|to)\s*\d{1,2}\s*\+?\s*)?(?:years?|yrs?)\b", re.I)
_BULLET = re.compile(r"^([-*•·▪‣]|\d+[.)])\s+(.*)")


def _canon(term):
    t = re.sub(r"\s+", " ", term.lower().strip())
    return ALIASES.get(t, t)


# Words that name a whole discipline rather than a skill: alone they must not make a requirement "match".
GENERIC_TERMS = frozenset({"engineering", "analytics", "infrastructure", "data", "software", "systems", "development",
                           "platform", "technology", "tools", "tooling", "analysis", "learning", "management", "cloud",
                           "technical", "product", "business", "design", "research", "operations"})
# Vocabulary entries that are also everyday English words: only counted in their technical sense.
_AMBIGUOUS = {
    "go": re.compile(r"\bGolang\b|\b(?:Python|Java|JavaScript|TypeScript|Rust|Ruby|C\+\+|C#|Scala|Kotlin|PHP|Swift|Elixir)\b[^.\n]{0,12}\bGo\b|"
                     r"\bGo\b\s*(?:,|/|\bor\b|\band\b)\s*(?:Python|Java|JavaScript|TypeScript|Rust|Ruby|C\+\+|C#|Scala|Kotlin|PHP|Swift)\b|"
                     r"\bGo\s+(?:programming|language|developer|services?)\b|\b(?:in|using|with)\s+Go\b|\(Go\)"),
    "rest": re.compile(r"\bREST(?:ful)?\b"),
}
_OR_MARKERS = re.compile(r"\b(?:one or more of|any of|at least one(?: of)?|one of|or similar|or equivalent|such as|e\.g\.|for example|"
                         r"including|like)\b", re.I)
_N_OF = re.compile(r"\b(\d|two|three|four|five)\s*(?:\+|or more)\s*of\b", re.I)
_NUM = {"two": 2, "three": 3, "four": 4, "five": 5}


def _is_noise(line):
    return bool(_NOISE.search(line)) or len(line.strip(" -•*")) < 3


def _classify_heading(line):
    """('req'|'pref'|'stop'|None, is_heading). `None` means a sub-heading that keeps the current section."""
    plain = line.lstrip("#").strip().rstrip(":").strip()
    md = line.startswith("#")
    short = len(plain) <= 90
    looks = md or (short and (line.endswith(":") or line.isupper())) or \
        (len(plain) <= 60 and not re.search(r"[.!?,;]", plain) and bool(_REQ_HEAD.search(plain) or _PREF_HEAD.search(plain)
                                                                    or _STOP_HEAD.search(plain)))
    if not looks:
        return None, False
    if _STOP_HEAD.search(plain):
        if _REQ_FIRST.search(plain) and not re.search(r"pay|salary|compensation|equal|eeo", plain, re.I):
            return ("pref" if _PREF_HEAD.search(plain) else "req"), True  # e.g. "Responsibilities & Qualifications"
        return "stop", True
    if _PREF_HEAD.search(plain):
        return "pref", True
    if _REQ_HEAD.search(plain):
        return "req", True
    return ("stop" if md else None), True


def extract_requirements(text):
    """Pull requirement lines from posting text. Returns [{text, kind}].

    Bullets under requirement-style headings are `required`; under preferred-style headings (or
    containing preferred wording) `preferred`. Responsibilities, benefits, pay, EEO/self-id forms,
    company blurbs and other headings end a section, and noise lines are dropped. Only if no
    requirement section exists at all, falls back to requirement-sounding sentences."""
    lines, pending = [], ""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if _HARD_STOP_LINE.match(line):
            break
        if re.fullmatch(r"[-*•·▪‣]", line):  # bullet marker alone on its line: the item is the next line
            pending = line
            continue
        if line:
            lines.append((pending + " " + line).strip() if pending else line)
        pending = ""
    reqs, kind, section = [], "required", None
    loose, saw_bullet = [], False  # non-bullet lines inside a section, used only if it had no bullets

    def flush():
        if section and not saw_bullet:
            reqs.extend(loose)

    for line in lines:
        bullet = _BULLET.match(line)
        if not bullet:
            sec, is_head = _classify_heading(line)
            if is_head:
                if sec is not None:
                    flush()
                    section, loose, saw_bullet = (None if sec == "stop" else sec), [], False
                    kind = "preferred" if sec == "pref" else "required"
                continue
        body = re.sub(r"^(?:[-*•·▪‣]\s+)+", "", (bullet.group(2) if bullet else line).strip())
        if not section or _is_noise(body):
            continue
        item = {"text": body, "kind": "preferred" if (kind == "preferred" or _PREF_HEAD.search(body)) else "required"}
        if bullet:
            saw_bullet = True
            reqs.append(item)
        elif len(body) <= 300 and _REQ_CUE.search(body) and not _BLURB_START.match(body):
            if saw_bullet and re.match(r"(?:must|required|minimum)\b", body, re.I):
                reqs.append(item)  # a trailing "Must be ..." line after the bullets is still a requirement
            else:
                loose.append(item)
    flush()
    if reqs:
        return reqs
    for sent in re.split(r"(?<=[.!?])\s+|\n", "\n".join(lines)):  # unstructured fallback
        t = sent.strip()
        if 12 <= len(t) <= 300 and not _is_noise(t) and not _BLURB_START.match(t) \
                and re.search(r"experience|proficien|knowledge of|familiar|must|required|\byears?\b", t, re.I):
            reqs.append({"text": t, "kind": "preferred" if _PREF_HEAD.search(t) else "required"})
    return reqs


def _has_term(text, term):
    return re.search(r"(?<![a-z0-9+#.])" + re.escape(term) + r"(?![a-z0-9+#])", text) is not None


def load_profile(source):
    if isinstance(source, str):
        with open(source, encoding="utf-8") as f:
            source = json.load(f)
    return source or {}


def _generic(profile):
    return frozenset(_canon(x) for x in profile.get("generic_terms", GENERIC_TERMS))


def _profile_terms(profile):
    terms = set()
    for key in ("skills", "tools", "domains"):
        terms.update(_canon(x) for x in profile.get(key, []))
    for canon, alts in (profile.get("aliases") or {}).items():
        if _canon(canon) in terms:
            terms.update(_canon(a) for a in alts)
    terms.update(_canon(k) for k in (profile.get("years") or {}))
    return terms


def _req_terms(text, extra_vocab, generic=GENERIC_TERMS):
    """Skill terms a requirement line asks for. Ambiguous words (go, rest) only count in their technical
    sense; generic discipline words (engineering, analytics, ...) only count as part of a longer phrase."""
    low = text.lower()
    found = []
    candidates = set(VOCAB) | {t for t in extra_vocab if t not in generic} | set(ALIASES)
    for term in sorted(candidates, key=len, reverse=True):
        if _has_term(low, term):
            c = _canon(term)
            if c in _AMBIGUOUS and not _AMBIGUOUS[c].search(text):
                continue
            if c not in found:
                found.append(c)
    return found


def _group_size(text, n_terms):
    """How many of the listed terms satisfy the requirement: 'any of / one or more of / X or Y' -> 1,
    '3 or more of' -> 3, plain 'X and Y' -> all."""
    m = _N_OF.search(text)
    if m:
        v = m.group(1).lower()
        return max(1, min(n_terms, int(v) if v.isdigit() else _NUM[v]))
    if n_terms > 1 and (_OR_MARKERS.search(text) or (re.search(r"\bor\b|/", text) and not re.search(r"\band\b|&", text))):
        return 1
    return n_terms


def score_requirement(req, profile, terms=None):
    terms = terms if terms is not None else _profile_terms(profile)
    generic = _generic(profile)
    text = req["text"]
    req_terms = _req_terms(text, terms, generic)
    have = [t for t in req_terms if t in terms and t not in generic]
    lack = [t for t in req_terms if t not in have]
    if req_terms:
        need = _group_size(text, len(req_terms))
        ratio = min(1.0, len(have) / need)
        status = MATCHED if ratio >= 1 else PARTIAL if ratio >= 0.5 else MISSING
        if status == MATCHED:
            lack = []  # satisfied alternatives are not gaps
    else:  # no recognisable skill terms: whole-phrase overlap with the profile, ignoring generic words
        low = " " + re.sub(r"[^a-z0-9+#./ ]+", " ", text.lower()) + " "
        phrases = [t for t in terms if t not in generic and (" " in t or len(t) > 3)]
        hit = sorted(t for t in phrases if re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", low))
        have, lack = hit, []
        status = MATCHED if hit else MISSING
    ym = _YEARS.search(text)
    years_req = int(ym.group(1)) if ym else None
    years_have = None
    if years_req is not None:
        per = {_canon(k): v for k, v in (profile.get("years") or {}).items()}
        years_have = max([per[t] for t in req_terms if t in per] or [profile.get("years_experience") or 0])
        if years_have < years_req:
            short = PARTIAL if years_have >= years_req / 2 else MISSING
            status = short if VALUE[short] < VALUE[status] else status
    return {"text": text, "kind": req["kind"], "status": status, "matched_terms": have, "missing_terms": lack,
            "years_required": years_req, "years_have": years_have}


def score_posting(text, profile, requirements=None):
    """Score posting text (or a pre-structured `requirements` list of strings/dicts) against a profile."""
    profile = load_profile(profile)
    reqs = [r if isinstance(r, dict) else {"text": r, "kind": "required"} for r in (requirements or [])] \
        or extract_requirements(text)
    terms = _profile_terms(profile)
    rows = [score_requirement(r, profile, terms) for r in reqs]
    counts = {MATCHED: 0, PARTIAL: 0, MISSING: 0}
    for r in rows:
        counts[r["status"]] += 1
    total_w = sum(WEIGHT[r["kind"]] for r in rows)
    score = None if not rows else round(100 * sum(WEIGHT[r["kind"]] * VALUE[r["status"]] for r in rows) / total_w, 1)
    gaps = [f"{r['status']}: {r['text'][:120]}" + (f" (need {', '.join(r['missing_terms'])})" if r["missing_terms"] else "")
            for r in rows if r["status"] != MATCHED and r["kind"] == "required"]
    return {"score": score, "counts": counts, "requirements": rows, "gaps": gaps,
            "note": "no requirements found in posting text" if not rows else None}


def rank(items):
    """Sort dicts with a `coverage_score` (None last), best first. Stable."""
    return sorted(items, key=lambda p: -(p.get("coverage_score") if p.get("coverage_score") is not None else -1))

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
_REQ_HEAD = re.compile(r"(requirements?|qualifications?|what you(?:'|’)?ll need|must[- ]have|you have|about you|"
                       r"who you are|what we(?:'|’)?re looking for|minimum qualifications?)", re.I)
_PREF_HEAD = re.compile(r"(preferred|nice[- ]to[- ]have|bonus|a plus|desired|extra credit)", re.I)
_OTHER_HEAD = re.compile(r"(responsibilities|what you(?:'|’)?ll do|benefits|perks|about us|about the (?:role|team|company)|"
                         r"compensation|salary|equal opportunity|how to apply)", re.I)
_YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:(?:-|–|to)\s*\d{1,2}\s*)?(?:years?|yrs?)\b", re.I)


def _canon(term):
    t = re.sub(r"\s+", " ", term.lower().strip())
    return ALIASES.get(t, t)


def _has_term(text, term):
    return re.search(r"(?<![a-z0-9+#.])" + re.escape(term) + r"(?![a-z0-9+#])", text) is not None


def load_profile(source):
    if isinstance(source, str):
        with open(source, encoding="utf-8") as f:
            source = json.load(f)
    return source or {}


def extract_requirements(text):
    """Pull requirement lines from posting text. Returns [{text, kind}]; lines under a
    preferred-style heading (or containing such wording) are `preferred`."""
    reqs, section, kind = [], None, "required"
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        bullet = re.match(r"^([-*•·▪‣]|\d+[.)])\s+(.*)", line)
        body = bullet.group(2) if bullet else line
        is_heading = not bullet and len(line) <= 70 and (line.endswith(":") or line.isupper() or line.startswith("#"))
        if is_heading:
            if _PREF_HEAD.search(line):
                section, kind = "req", "preferred"
            elif _REQ_HEAD.search(line):
                section, kind = "req", "required"
            elif _OTHER_HEAD.search(line):
                section = None
            continue
        if section == "req" and bullet:
            reqs.append({"text": body.rstrip(), "kind": "preferred" if _PREF_HEAD.search(body) else kind})
    if not reqs:  # unstructured text: fall back to sentences that read like requirements
        for sent in re.split(r"(?<=[.!?])\s+|\n", text or ""):
            s = sent.strip()
            if 12 <= len(s) <= 300 and re.search(r"experience|proficien|knowledge of|familiar|must|required|years", s, re.I):
                reqs.append({"text": s, "kind": "preferred" if _PREF_HEAD.search(s) else "required"})
    return reqs


def _profile_terms(profile):
    terms = set()
    for key in ("skills", "tools", "domains"):
        terms.update(_canon(x) for x in profile.get(key, []))
    for canon, alts in (profile.get("aliases") or {}).items():
        if _canon(canon) in terms:
            terms.update(_canon(a) for a in alts)
    terms.update(_canon(k) for k in (profile.get("years") or {}))
    return terms


def _req_terms(text, extra_vocab):
    low = text.lower()
    found = []
    candidates = set(VOCAB) | set(extra_vocab) | set(ALIASES)
    for term in sorted(candidates, key=len, reverse=True):
        if _has_term(low, term):
            c = _canon(term)
            if c not in found:
                found.append(c)
    return found


def score_requirement(req, profile, terms=None):
    terms = terms if terms is not None else _profile_terms(profile)
    text = req["text"]
    req_terms = _req_terms(text, terms)
    have = [t for t in req_terms if t in terms]
    lack = [t for t in req_terms if t not in terms]
    if req_terms:
        ratio = len(have) / len(req_terms)
        status = MATCHED if ratio == 1 else PARTIAL if ratio >= 0.5 else MISSING
    else:  # no recognisable skill terms: fall back to word overlap with the profile
        words = {w for w in re.findall(r"[a-z][a-z+#.\-]{2,}", text.lower()) if w not in STOP}
        prof_words = {w for t in terms for w in t.split()}
        hit = words & prof_words
        ratio = len(hit) / len(words) if words else 0
        have, lack = sorted(hit), []
        status = MATCHED if ratio >= 0.6 else PARTIAL if ratio >= 0.25 else MISSING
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

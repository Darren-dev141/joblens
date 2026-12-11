"""Tailoring Brief and ATS Application-Fill Packet (deterministic, human-gated, stdlib only).

* `tailor(...)` -> Tailoring Brief for a verified LIVE ledger posting: per-requirement matched / partial /
  missing (from the posting's real extracted requirement lines), prioritized keyword gaps, a
  bullet-alignment map against the profile's projects / experience, the stored pre-flight verdict, and
  an optional prompt block to hand to an LLM of your choice.
* `prep_apply(...)` -> Application-Fill Packet: copy-ready values for the standard Greenhouse / Lever /
  Ashby fields, role-specific question prompts and the checklist of fields only a human may fill.
  Hard gate: refuses a posting that is not LIVE, is pre-flight HARD_STOP, or is already applied to,
  unless force=True. Every call writes a hash-chained receipt (PREP_APPLY / PREP_APPLY_REFUSED).
  Nothing is ever submitted: this module makes no network calls at all.
Profiles are supplied at runtime; nothing personal is stored in the repo.
"""
import hashlib
import json
import re
import urllib.parse

from . import ledger as ledger_mod, scorer

PREP_APPLY = "PREP_APPLY"
PREP_APPLY_REFUSED = "PREP_APPLY_REFUSED"
_WORD = re.compile(r"[a-z0-9][a-z0-9+#.]*")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


class PrepApplyRefused(Exception):
    def __init__(self, reasons, receipt=None):
        super().__init__("; ".join(reasons))
        self.reasons, self.receipt = reasons, receipt


def _text(posting):
    return (posting.get("raw") or {}).get("text") or ""


def _posting(led, ref):
    p = led.get_posting(ref)
    if p is None:
        raise KeyError(f"no such posting in ledger: {ref!r} (ingest it first)")
    return p


def _tokens(s):
    return {t.strip(".") for t in _WORD.findall((s or "").lower())} - scorer.STOP - {""}


def _bullets(profile):
    out = []
    for kind in ("experience", "projects"):
        for item in profile.get(kind) or []:
            if isinstance(item, str):
                item = {"name": item, "bullets": [item]}
            src = item.get("name") or item.get("title") or item.get("org") or kind
            for b in item.get("bullets") or []:
                out.append({"source": f"{kind}:{src}", "text": b, "tokens": _tokens(b)})
    return out


def keyword_gaps(rows, text):
    low = text.lower()
    gaps = {}
    for r in rows:
        if r["status"] == scorer.MATCHED:
            continue
        w = 2.0 if r["kind"] == "required" else 1.0
        for t in r["missing_terms"]:
            g = gaps.setdefault(t, {"term": t, "weight": 0.0, "required": False, "mentions": 0})
            g["weight"] += w
            g["required"] = g["required"] or r["kind"] == "required"
    for g in gaps.values():
        g["mentions"] = len(re.findall(r"(?<![a-z0-9])" + re.escape(g["term"]) + r"(?![a-z0-9])", low))
        g["priority"] = round(g["weight"] * (1 + g["mentions"]), 2)
    return sorted(gaps.values(), key=lambda g: (-g["priority"], g["term"]))


def bullet_map(rows, profile, per_req=2):
    bullets = _bullets(profile)
    out = []
    for i, r in enumerate(rows):
        req_tok = _tokens(r["text"]) | set(r["matched_terms"]) | set(r["missing_terms"])
        scored = []
        for b in bullets:
            shared = sorted(req_tok & b["tokens"])
            if shared:
                scored.append((len(shared) / (len(req_tok) or 1), b, shared))
        scored.sort(key=lambda x: (-x[0], x[1]["source"], x[1]["text"]))
        out.append({"requirement_index": i, "requirement": r["text"], "status": r["status"],
                    "evidence": [{"source": b["source"], "bullet": b["text"], "overlap": round(s, 3), "shared_terms": sh}
                                 for s, b, sh in scored[:per_req]],
                    "action": ("cite" if scored and r["status"] == scorer.MATCHED else
                               "strengthen: rewrite the closest bullet to name the missing terms honestly, only if true"
                               if scored else "gap: no profile evidence; do not claim it")})
    return out


def tailor(led, ref, profile, *, export_prompt=False, require_live=True):
    posting = _posting(led, ref)
    if require_live and posting["status"] != "LIVE":
        raise ValueError(f"posting {posting['id']} is {posting['status']}, not LIVE: re-check it before tailoring")
    text = _text(posting)
    if not text:
        raise ValueError(f"posting {posting['id']} has no stored text (re-ingest it)")
    profile = scorer.load_profile(profile)
    sc = scorer.score_posting(text, profile)
    rows = sc["requirements"]
    raw = posting.get("raw") or {}
    brief = {
        "kind": "TAILORING_BRIEF", "posting_id": posting["id"], "url": posting["canonical_url"],
        "employer": posting["employer"], "title": posting["title"], "location": posting["location"],
        "status": posting["status"], "coverage_score": sc["score"], "counts": sc["counts"],
        "requirements": {k: [{"text": r["text"], "kind": r["kind"], "matched_terms": r["matched_terms"],
                              "missing_terms": r["missing_terms"], "years_required": r["years_required"],
                              "years_have": r["years_have"]} for r in rows if r["status"] == k]
                         for k in (scorer.MATCHED, scorer.PARTIAL, scorer.MISSING)},
        "keyword_gaps": keyword_gaps(rows, text),
        "bullet_alignment": bullet_map(rows, profile),
        "preflight": {"verdict": posting.get("preflight_verdict"), "reasons": raw.get("preflight_reasons") or []},
        "source_text_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    if export_prompt:
        brief["llm_prompt"] = export_prompt_block(brief)
    return brief


def export_prompt_block(brief):
    gaps = ", ".join(g["term"] for g in brief["keyword_gaps"][:12]) or "none"
    lines = [f"Tailor my resume bullets for: {brief['title']} at {brief['employer']} ({brief['url']}).",
             "Rules: use only facts present in my bullets below; never invent skills, employers, dates or numbers;",
             "if a requirement has no evidence, say so instead of claiming it.", "", "Requirements (verbatim):"]
    for k in (scorer.MATCHED, scorer.PARTIAL, scorer.MISSING):
        lines += [f"- [{k}] {r['text']}" for r in brief["requirements"][k]]
    lines += ["", f"Keyword gaps (priority order): {gaps}", "", "My closest bullets per requirement:"]
    for m in brief["bullet_alignment"]:
        for e in m["evidence"]:
            lines.append(f"- req {m['requirement_index']}: ({e['source']}) {e['bullet']}")
    return "\n".join(lines)


def brief_markdown(brief):
    md = [f"# Tailoring Brief: {brief['title']} @ {brief['employer']}", "",
          f"- URL: {brief['url']}", f"- Ledger id: {brief['posting_id']} | status: {brief['status']}",
          f"- Coverage: {brief['coverage_score']} | counts: {json.dumps(brief['counts'])}",
          f"- Pre-flight: {brief['preflight']['verdict']}" +
          (" (" + "; ".join(_reason(r) for r in brief['preflight']['reasons']) + ")" if brief['preflight']['reasons'] else ""), ""]
    for k in (scorer.MATCHED, scorer.PARTIAL, scorer.MISSING):
        md.append(f"## {k.title()} ({len(brief['requirements'][k])})")
        md += [f"- {r['text']}" + (f"  _(need: {', '.join(r['missing_terms'])})_" if r["missing_terms"] else "")
               for r in brief["requirements"][k]] or ["- none"]
        md.append("")
    md.append("## Keyword gaps (priority order)")
    md += [f"- **{g['term']}** priority {g['priority']} ({'required' if g['required'] else 'preferred'}, {g['mentions']} mentions)"
           for g in brief["keyword_gaps"]] or ["- none"]
    md += ["", "## Bullet alignment"]
    for m in brief["bullet_alignment"]:
        md.append(f"- [{m['status']}] {m['requirement'][:140]}")
        md += [f"  - {e['source']}: {e['bullet']} (overlap {e['overlap']})" for e in m["evidence"]]
        md.append(f"  - action: {m['action']}")
    if brief.get("llm_prompt"):
        md += ["", "## LLM prompt (optional, paste into your own model)", "", "```", brief["llm_prompt"], "```"]
    return "\n".join(md) + "\n"


# ------------------------------------------------------------------ prep-apply

def ats_of(url):
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if "greenhouse" in host or "gh_jid" in url:
        return "greenhouse"
    if "lever.co" in host:
        return "lever"
    if "ashbyhq.com" in host:
        return "ashby"
    return "other"


def _split_name(name):
    parts = (name or "").split()
    return (parts[0], " ".join(parts[1:])) if parts else ("", "")


def validate_profile(profile):
    problems = []
    if not (profile.get("name") or "").strip():
        problems.append("name missing")
    if not _EMAIL.match(profile.get("email") or ""):
        problems.append("email missing or invalid")
    phone = re.sub(r"\D", "", profile.get("phone") or "")
    if profile.get("phone") and len(phone) < 10:
        problems.append("phone has fewer than 10 digits")
    for k, u in (profile.get("links") or {}).items():
        p = urllib.parse.urlparse(u or "")
        if p.scheme not in ("http", "https") or not p.hostname:
            problems.append(f"link {k!r} is not an http(s) URL")
    return problems


def field_map(ats, profile):
    first, last = _split_name(profile.get("name"))
    links = profile.get("links") or {}
    auth = profile.get("work_authorization")
    spons = profile.get("requires_sponsorship")
    spons_s = None if spons is None else ("Yes" if spons else "No")
    common = {"location": profile.get("location"), "work_authorization": auth, "requires_sponsorship": spons_s}
    if ats == "greenhouse":
        f = {"first_name": first, "last_name": last, "email": profile.get("email"), "phone": profile.get("phone"),
             "LinkedIn Profile": links.get("linkedin"), "Website": links.get("portfolio") or links.get("github"),
             "GitHub": links.get("github"), **common}
    elif ats == "lever":
        f = {"name": profile.get("name"), "email": profile.get("email"), "phone": profile.get("phone"),
             "org (current company)": profile.get("current_company"), "urls[LinkedIn]": links.get("linkedin"),
             "urls[GitHub]": links.get("github"), "urls[Portfolio]": links.get("portfolio"), **common}
    else:  # ashby system fields, or a generic form
        f = {"_systemfield_name" if ats == "ashby" else "name": profile.get("name"),
             "_systemfield_email" if ats == "ashby" else "email": profile.get("email"),
             "phone": profile.get("phone"), "linkedin": links.get("linkedin"), "github": links.get("github"),
             "portfolio": links.get("portfolio"), **common}
    return {k: v for k, v in f.items() if v not in (None, "")}, sorted(k for k, v in f.items() if v in (None, ""))


def qa_prompts(posting, profile):
    text, low = _text(posting), _text(posting).lower()
    ans = profile.get("answers") or {}
    q = [{"key": "why_company", "prompt": f"Why do you want to work at {posting['employer']}?"},
         {"key": "why_role", "prompt": f"Why are you a fit for {posting['title']}? (use the Tailoring Brief's matched lines)"}]
    if re.search(r"relocat", low):
        q.append({"key": "relocation", "prompt": "Are you willing to relocate?"})
    if re.search(r"clearance|ts/sci|top secret", low):
        q.append({"key": "clearance", "prompt": "Do you hold / can you obtain the required security clearance?"})
    if re.search(r"sponsor|visa|authoriz", low):
        q.append({"key": "sponsorship", "prompt": "Will you now or in the future require visa sponsorship?"})
    if re.search(r"\b(hybrid|on-?site|in office|in-office)\b", low):
        q.append({"key": "work_mode", "prompt": "Can you work the stated hybrid / on-site schedule?"})
    if re.search(r"salary|compensation|pay range|\$\d", low):
        q.append({"key": "compensation", "prompt": "What are your compensation expectations?"})
    m = scorer._YEARS.search(text)
    if m:
        q.append({"key": "years", "prompt": f"The posting asks for {m.group(0).strip()}: how many years do you have?"})
    for item in q:
        if item["key"] in ans:
            item["draft_answer"] = ans[item["key"]]
    return q


def _receipt(log, posting, status, reason, payload, now):
    if log is None:
        return None
    return log.append(url=posting["canonical_url"], status=status, source="prep-apply", reason=reason,
                      title=posting.get("title"), now=now,
                      content_hash=hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest())


def _reason(r):
    if isinstance(r, dict):
        return f"{r.get('rule', '?')}: {r.get('detail') or r.get('evidence') or ''}".strip()
    return str(r)


def gate(led, posting, lane=None):
    reasons = []
    if posting["status"] != "LIVE":
        reasons.append(f"status {posting['status']} (only verified LIVE postings may be prepared)")
    if posting.get("preflight_verdict") == "HARD_STOP":
        reasons.append("pre-flight HARD_STOP: " + "; ".join(_reason(r) for r in ((posting.get("raw") or {}).get("preflight_reasons") or [])))
    if led.is_handled(posting["id"], lane):
        sts = sorted({a["status"] for a in led.applications_for(posting["id"]) if a["status"] not in ledger_mod.OPEN_STATES})
        reasons.append(f"already handled ({', '.join(sts)})")
    return reasons


def prep_apply(led, ref, profile, *, receipts=None, force=False, lane="", now=None, record_plan=True):
    posting = _posting(led, ref)
    profile = scorer.load_profile(profile)
    reasons = gate(led, posting, lane or None)
    if reasons and not force:
        rc = _receipt(receipts, posting, PREP_APPLY_REFUSED, "; ".join(reasons), {"posting_id": posting["id"], "reasons": reasons}, now)
        raise PrepApplyRefused(reasons, rc)
    ats = ats_of(posting["canonical_url"])
    fields, missing = field_map(ats, profile)
    problems = validate_profile(profile)
    checklist = ["Upload resume file (never auto-attached)", "Review every pre-filled value against the live form",
                 "Answer any employer-specific custom questions on the form",
                 "Voluntary EEO / self-identification questions: yours alone to answer or decline",
                 "Press Submit yourself: JobLens never submits applications"]
    checklist += [f"Fill missing field: {m}" for m in missing]
    checklist += [f"Fix profile: {p}" for p in problems]
    packet = {"kind": "APPLICATION_FILL_PACKET", "posting_id": posting["id"], "url": posting["canonical_url"],
              "employer": posting["employer"], "title": posting["title"], "ats": ats, "status": posting["status"],
              "preflight": posting.get("preflight_verdict"), "fields": fields, "missing_fields": missing,
              "profile_problems": problems, "valid": not problems, "questions": qa_prompts(posting, profile),
              "human_checklist": checklist, "forced": bool(reasons), "forced_over": reasons,
              "submitted": False, "network_calls": 0}
    rc = _receipt(receipts, posting, PREP_APPLY, ("FORCED over: " + "; ".join(reasons)) if reasons else "gates passed", packet, now)
    packet["receipt_hash"] = rc["receipt_hash"] if rc else None
    if record_plan and not led.applications_for(posting["id"]):
        led.record_application(posting["id"], lane=lane or "", status="PLANNED", notes="prep-apply packet generated")
    return packet


def packet_markdown(p):
    md = [f"# Application-Fill Packet: {p['title']} @ {p['employer']}", "",
          f"- URL: {p['url']} | ATS: {p['ats']} | status: {p['status']} | pre-flight: {p['preflight']}",
          f"- Receipt: {p.get('receipt_hash')}" + (f" | FORCED over: {'; '.join(p['forced_over'])}" if p["forced"] else ""),
          "- Nothing has been submitted. Copy values into the form yourself.", "", "## Fields (copy-ready)"]
    md += [f"- **{k}**: {v}" for k, v in p["fields"].items()]
    md += ["", "## Questions to answer"]
    md += [f"- {q['prompt']}" + (f"\n  - draft: {q['draft_answer']}" if q.get("draft_answer") else "") for q in p["questions"]]
    md += ["", "## Human checklist"] + [f"- [ ] {c}" for c in p["human_checklist"]]
    return "\n".join(md) + "\n"

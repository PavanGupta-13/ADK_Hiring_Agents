# =============================================================================
# hiring_workflow.py
# 4-agent hiring pipeline (Job Role Creation is now a separate service).
#
# Agents:
#   1. Resume Screening Agent      — parse + score resumes vs JD
#   2. Chatbot Screening Agent     — send invite URLs to qualified candidates
#   3. Response Analysis Agent     — fetch transcripts, score + combine
#   4. Shortlisting Agent          — rank, threshold, notify HR
#
# Run:
#   python hiring_workflow.py --role-id sw-dev-dbs-hyd --resumes r1.pdf r2.txt
#
# Prerequisites:
#   1. python jd_service.py --input "Software Developer at DBS Bank, ..."
#   2. python screening_chat_server.py     (must be running for invite URLs to work)
# =============================================================================

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import smtplib
import time
import uuid
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Optional

from google.adk.agents import LlmAgent, SequentialAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools import ToolContext
from google.adk.types import Content, Part

from jd_store import jd_store
from response_store import get_transcript, init_db

# Optional PDF backends
try:
    import pdfplumber
    _PDF_BACKEND = "pdfplumber"
except ImportError:
    pdfplumber = None   # type: ignore
    try:
        import fitz
        _PDF_BACKEND = "pymupdf"
    except ImportError:
        fitz = None     # type: ignore
        _PDF_BACKEND   = "none"

# =============================================================================
# CONFIG
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("hiring_workflow")

SMTP_USER         = os.getenv("SMTP_USER", "")
SMTP_PASS         = os.getenv("SMTP_PASS", "")
SMTP_HOST         = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT         = int(os.getenv("SMTP_PORT", "587"))
CHAT_SERVER_BASE  = os.getenv("CHAT_SERVER_BASE", "http://localhost:8080")
MODEL             = os.getenv("ADK_MODEL", "gemini-2.0-flash-exp")
RESUME_THRESHOLD  = int(os.getenv("RESUME_THRESHOLD", "70"))
SHORTLIST_THRESHOLD = int(os.getenv("SHORTLIST_THRESHOLD", "80"))

# =============================================================================
# PRIVATE HELPERS
# =============================================================================

_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
_YEAR_RE  = re.compile(r"\b(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", re.IGNORECASE)

_SKILL_VOCAB = {
    "python","java","javascript","typescript","node","nodejs","node.js",
    "go","golang","rust","c++","c#","scala","ruby","php","swift",
    "react","vue","angular","html","css","tailwind","nextjs","next.js",
    "express","fastapi","django","spring","flask","graphql","rest",
    "microservices","kafka","rabbitmq","redis","nginx",
    "oracle","postgres","postgresql","mysql","mongodb","dynamodb",
    "sql","nosql","dba","oracle dba",
    "aws","gcp","azure","docker","kubernetes","k8s","terraform",
    "ci/cd","jenkins","github actions","devops","sre",
    "spark","hadoop","pandas","numpy","ml","ai","llm",
}

def _normalise(t: str) -> str:
    return t.lower().strip()

def _extract_skills(text: str) -> List[str]:
    lower = _normalise(text)
    found = []
    for skill in _SKILL_VOCAB:
        pat = r"(?<![a-zA-Z0-9.])" + re.escape(skill) + r"(?![a-zA-Z0-9.])"
        if re.search(pat, lower):
            found.append(skill)
    return sorted(set(found))

def _extract_experience(text: str) -> int:
    return max((int(m) for m in _YEAR_RE.findall(text)), default=0)

def _extract_name(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        tokens = line.split()
        if 2 <= len(tokens) <= 4 and all(t[0].isupper() and t.isalpha() for t in tokens):
            return line
    return "Unknown Candidate"

def _read_file(path_or_text: str) -> str:
    p = Path(path_or_text)
    if p.exists():
        if p.suffix.lower() == ".pdf":
            return _read_pdf(p)
        return p.read_text(encoding="utf-8", errors="ignore")
    return path_or_text

def _read_pdf(path: Path) -> str:
    if _PDF_BACKEND == "pdfplumber":
        parts: List[str] = []
        with pdfplumber.open(str(path)) as pdf:
            for pg in pdf.pages:
                t = pg.extract_text()
                if t:
                    parts.append(t)
        return "\n".join(parts)
    if _PDF_BACKEND == "pymupdf":
        doc = fitz.open(str(path))       # type: ignore[attr-defined]
        return "\n".join(pg.get_text() for pg in doc)
    logger.warning("No PDF backend — empty text for %s", path)
    return ""

def _safe_json(s: str) -> Any:
    s = s.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    return json.loads(s)

# =============================================================================
# TOOLS
# =============================================================================

# ── Tool 1: parse_resume ──────────────────────────────────────────────────────

def parse_resume(resume_path_or_text: str, tool_context: ToolContext) -> str:
    """
    Parse a resume from a file path (.pdf / .txt) or raw text.
    Returns JSON: {name, email, skills, experience, raw_text}.
    """
    try:
        raw = _read_file(resume_path_or_text)
    except Exception as exc:
        return json.dumps({"error": str(exc), "name": "Unknown",
                           "email": "", "skills": [], "experience": 0})

    emails = _EMAIL_RE.findall(raw)
    result = {
        "name":       _extract_name(raw),
        "email":      emails[0] if emails else "",
        "skills":     _extract_skills(raw),
        "experience": _extract_experience(raw),
        "raw_text":   raw[:3000],
    }
    logger.info("parse_resume: name=%s email=%s skills=%s exp=%d",
                result["name"], result["email"], result["skills"], result["experience"])
    return json.dumps(result)


# ── Tool 2: compute_match_score ───────────────────────────────────────────────

def compute_match_score(job_criteria_json: str, resume_parsed_json: str,
                         tool_context: ToolContext) -> str:
    """
    Score a resume against job criteria (0–100).
    Returns JSON: {score, reasons}.
    """
    try:
        job    = _safe_json(job_criteria_json)
        resume = _safe_json(resume_parsed_json)
    except (json.JSONDecodeError, ValueError) as exc:
        return json.dumps({"score": 0, "reasons": [f"Parse error: {exc}"]})

    reasons: List[str] = []
    score = 0.0

    # Must-have skills (50 pts)
    must     = [s.lower() for s in job.get("must_have_skills", [])]
    r_skills = [s.lower() for s in resume.get("skills", [])]
    matched  = [s for s in must if any(s in rs or rs in s for rs in r_skills)]
    if must:
        ratio = len(matched) / len(must)
        pts   = ratio * 50
        score += pts
        reasons.append(f"Must-have: {len(matched)}/{len(must)} matched {matched} → +{pts:.0f}pts")
    else:
        score += 25
        reasons.append("No must-have list — +25pts neutral")

    # Nice-to-have (20 pts)
    nice    = [s.lower() for s in job.get("nice_to_have_skills", [])]
    n_match = [s for s in nice if any(s in rs or rs in s for rs in r_skills)]
    if nice:
        pts    = (len(n_match) / len(nice)) * 20
        score += pts
        reasons.append(f"Nice-to-have: {len(n_match)}/{len(nice)} matched → +{pts:.0f}pts")

    # Experience (20 pts)
    req_nums    = re.findall(r"\d+", str(job.get("experience_years", "0")))
    min_exp     = int(req_nums[0]) if req_nums else 0
    max_exp     = int(req_nums[1]) if len(req_nums) > 1 else min_exp + 5
    cand_exp    = resume.get("experience", 0)
    if min_exp <= cand_exp <= max_exp:
        score += 20
        reasons.append(f"Experience {cand_exp}y in range {min_exp}–{max_exp}y → +20pts")
    elif cand_exp > max_exp:
        score += 15
        reasons.append(f"Over-experienced ({cand_exp}y) → +15pts")
    elif cand_exp >= max(min_exp - 1, 0):
        score += 10
        reasons.append(f"Slightly under ({cand_exp}y vs {min_exp}y) → +10pts")
    else:
        reasons.append(f"Insufficient experience ({cand_exp}y vs {min_exp}y) → +0pts")

    # Valid email (10 pts)
    email = resume.get("email", "")
    if email and _EMAIL_RE.fullmatch(email):
        score += 10
        reasons.append(f"Valid email ({email}) → +10pts")
    else:
        reasons.append("No valid email → +0pts")

    final = min(100, max(0, int(round(score))))
    logger.info("compute_match_score: %s score=%d", resume.get("name", "?"), final)
    return json.dumps({"score": final, "reasons": reasons})


# ── Tool 3: generate_chat_url ─────────────────────────────────────────────────

def generate_chat_url(role_id: str, candidate_id: str,
                       candidate_name: str, tool_context: ToolContext) -> str:
    """
    Build the screening interview URL pointing to the live chat server.
    Returns JSON: {url}.
    """
    import urllib.parse
    name_enc = urllib.parse.quote(candidate_name)
    url      = (f"{CHAT_SERVER_BASE.rstrip('/')}"
                f"/screen/{role_id}/{candidate_id}?name={name_enc}")
    logger.info("generate_chat_url: %s", url)
    return json.dumps({"url": url})


# ── Tool 4: send_email ────────────────────────────────────────────────────────

def send_email(to_email: str, subject: str, body: str,
               chatbot_url: str, tool_context: ToolContext) -> str:
    """
    Send an email via SMTP.  Returns JSON: {status, message}.
    """
    if not _EMAIL_RE.fullmatch(to_email.strip()):
        return json.dumps({"status": "failed",
                            "message": f"Invalid email: {to_email}"})

    if not SMTP_USER or not SMTP_PASS:
        msg = (f"SMTP not configured — would have sent to {to_email}. "
               f"Set SMTP_USER and SMTP_PASS env vars.")
        logger.warning("send_email: %s", msg)
        return json.dumps({"status": "skipped", "message": msg})

    html_body = f"""<html><body>
<p>{body.replace(chr(10), '<br>')}</p>
{"<p><b>Your interview link:</b> <a href='" + chatbot_url + "'>" + chatbot_url + "</a></p>" if chatbot_url else ""}
<p>Best regards,<br/>Talent Acquisition Team</p>
</body></html>"""

    msg_obj             = MIMEMultipart("alternative")
    msg_obj["Subject"]  = subject
    msg_obj["From"]     = SMTP_USER
    msg_obj["To"]       = to_email
    msg_obj.attach(MIMEText(body, "plain"))
    msg_obj.attach(MIMEText(html_body, "html"))

    for attempt in range(1, 4):
        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as srv:
                srv.ehlo(); srv.starttls(); srv.login(SMTP_USER, SMTP_PASS)
                srv.sendmail(SMTP_USER, [to_email], msg_obj.as_string())
            logger.info("send_email: sent to %s (attempt %d)", to_email, attempt)
            return json.dumps({"status": "sent",
                                "message": f"Email delivered to {to_email}"})
        except smtplib.SMTPException as exc:
            logger.warning("send_email: attempt %d failed – %s", attempt, exc)
            time.sleep(2 ** attempt)

    return json.dumps({"status": "failed",
                        "message": f"All attempts failed for {to_email}"})


# ── Tool 5: fetch_candidate_responses ────────────────────────────────────────

def fetch_candidate_responses(candidate_id: str, tool_context: ToolContext) -> str:
    """
    Fetch the completed interview transcript for a candidate from the
    response store (SQLite DB written by screening_chat_server.py).

    Returns JSON:
      {
        "status":            "completed" | "in_progress" | "not_found",
        "candidate_answers": str,   // all candidate responses concatenated
        "full_text":         str,   // full conversation with interviewer turns
        "summary":           str    // agent-generated summary
      }
    """
    data = get_transcript(candidate_id)
    if not data:
        logger.info("fetch_candidate_responses: no transcript for %s", candidate_id)
        return json.dumps({"status": "not_found", "candidate_answers": "",
                            "full_text": "", "summary": ""})

    logger.info("fetch_candidate_responses: %s status=%s msgs=%d",
                candidate_id, data["status"], len(data.get("messages", [])))
    return json.dumps({
        "status":            data["status"],
        "candidate_answers": data.get("candidate_answers", ""),
        "full_text":         data.get("full_text", ""),
        "summary":           data.get("summary", ""),
    })


# ── Tool 6: analyze_response ─────────────────────────────────────────────────

def analyze_response(response_text: str, job_criteria_json: str,
                      tool_context: ToolContext) -> str:
    """
    Score a candidate's interview response (0–100) on relevance, depth,
    confidence, and concrete examples.  Returns JSON: {chat_score, feedback}.
    """
    try:
        job = _safe_json(job_criteria_json)
    except (json.JSONDecodeError, ValueError):
        job = {}

    if not response_text or not response_text.strip():
        return json.dumps({"chat_score": 0,
                            "feedback": "No interview response recorded."})

    score = 0.0
    parts: List[str] = []

    # 1. Skill keyword relevance (40 pts)
    all_skills = (job.get("must_have_skills", []) +
                  job.get("nice_to_have_skills", []))
    mentioned  = [s for s in all_skills if s.lower() in response_text.lower()]
    if all_skills:
        pts    = (len(mentioned) / len(all_skills)) * 40
        score += pts
        parts.append(f"Relevance: {len(mentioned)}/{len(all_skills)} skills mentioned → {pts:.0f}/40pts")
    else:
        score += 20
        parts.append("Relevance: no benchmark skills → 20/40pts")

    # 2. Response depth / length (30 pts)
    words = len(response_text.split())
    if words >= 300:
        d = 30
    elif words >= 150:
        d = 20
    elif words >= 75:
        d = 12
    else:
        d = 5
    score += d
    parts.append(f"Depth: {words} words → {d}/30pts")

    # 3. Confidence / action-verb indicators (15 pts)
    action_verbs = ["led","built","designed","achieved","improved","delivered",
                    "owned","managed","reduced","increased","launched","deployed",
                    "architected","migrated","optimised","optimized","scaled"]
    conf = sum(1 for v in action_verbs if v in response_text.lower())
    c    = min(15, conf * 3)
    score += c
    parts.append(f"Confidence: {conf} action-verb hits → {c}/15pts")

    # 4. Concrete examples (15 pts)
    markers = ["for example","for instance","in my previous","at my last",
               "at my current","we built","i built","i designed","project",
               "team of","%","million","billion","production","deployed to"]
    ex   = sum(1 for m in markers if m in response_text.lower())
    e    = min(15, ex * 3)
    score += e
    parts.append(f"Examples: {ex} markers → {e}/15pts")

    final = min(100, max(0, int(round(score))))
    logger.info("analyze_response: chat_score=%d", final)
    return json.dumps({"chat_score": final, "feedback": "; ".join(parts)})


# ── Tool 7: generate_shortlist ────────────────────────────────────────────────

def generate_shortlist(candidate_evals_json: str, threshold: int,
                        tool_context: ToolContext) -> str:
    """
    Filter + rank candidates by total_eval >= threshold.
    Returns JSON: {shortlist, total_evaluated, total_shortlisted}.
    Writes result to session.state['final_shortlist'].
    """
    try:
        evals: List[Dict] = _safe_json(candidate_evals_json)
        if not isinstance(evals, list):
            raise ValueError("Expected JSON array")
    except (json.JSONDecodeError, ValueError) as exc:
        return json.dumps({"shortlist": [], "total_evaluated": 0,
                            "total_shortlisted": 0, "error": str(exc)})

    qualified = sorted(
        [e for e in evals if e.get("total_eval", 0) >= threshold],
        key=lambda x: x["total_eval"], reverse=True
    )
    shortlist = [
        {
            "rank":         i + 1,
            "name":         c.get("name", ""),
            "email":        c.get("email", ""),
            "resume_score": c.get("resume_score", 0),
            "chat_score":   c.get("chat_score", 0),
            "total_eval":   c.get("total_eval", 0),
            "feedback":     c.get("feedback", ""),
        }
        for i, c in enumerate(qualified)
    ]
    result = {
        "shortlist":         shortlist,
        "total_evaluated":   len(evals),
        "total_shortlisted": len(shortlist),
    }
    tool_context.state["final_shortlist"] = result
    logger.info("generate_shortlist: %d/%d shortlisted (threshold=%d)",
                len(shortlist), len(evals), threshold)
    return json.dumps(result)


# ── Tool 8: send_hr_notification ─────────────────────────────────────────────

def send_hr_notification(shortlist_json: str, hr_email: str,
                          tool_context: ToolContext) -> str:
    """Email the final shortlist report to the HR manager."""
    try:
        data = _safe_json(shortlist_json)
    except (json.JSONDecodeError, ValueError):
        data = {}

    candidates = data.get("shortlist", [])
    rows = "\n".join(
        f"  #{c['rank']}  {c.get('name',''):<25}  {c['email']:<32} "
        f"total={c['total_eval']}  resume={c['resume_score']}  chat={c['chat_score']}"
        for c in candidates
    )
    body = (
        f"Hiring Pipeline — Final Shortlist Report\n"
        f"{'='*55}\n"
        f"Total evaluated : {data.get('total_evaluated', 0)}\n"
        f"Total shortlisted: {data.get('total_shortlisted', 0)}\n\n"
        f"Ranked Candidates:\n{rows}\n\n"
        f"Full JSON Report:\n{json.dumps(data, indent=2)}"
    )
    return send_email(
        to_email     = hr_email,
        subject      = "[Hiring Pipeline] Final Candidate Shortlist",
        body         = body,
        chatbot_url  = "",
        tool_context = tool_context,
    )


# =============================================================================
# AGENT DEFINITIONS
# =============================================================================

# ── Agent 1 — Resume Screening ────────────────────────────────────────────────

resume_screening_agent = LlmAgent(
    name        = "resume_screening_agent",
    model       = MODEL,
    description = "Parses resumes and scores candidates against the job criteria.",
    instruction = f"""
You are an expert Resume Screener.

## Inputs from session state
- session.state['job_criteria']  : structured JSON job criteria
- session.state['resume_inputs'] : JSON array of resume texts or file paths

## Workflow
For EACH item in session.state['resume_inputs']:
  1. Call parse_resume(resume_path_or_text) → parsed dict.
  2. Call compute_match_score(job_criteria_json, resume_parsed_json) → score + reasons.
  3. Collect: {{"candidate_name": str, "email": str, "score": int, "reasons": [str]}}

## Output
Produce a JSON array of ALL candidates sorted descending by score:
[{{"candidate_name":str,"email":str,"score":int,"reasons":[str]}}, ...]

The passing threshold for the next stage is {RESUME_THRESHOLD}.
Store this array in session.state['resume_scores'] and respond with ONLY the JSON array.
""",
    tools = [parse_resume, compute_match_score],
)


# ── Agent 2 — Chatbot Screening ───────────────────────────────────────────────

chatbot_screening_agent = LlmAgent(
    name        = "chatbot_screening_agent",
    model       = MODEL,
    description = "Sends personalised interview invitations to qualified candidates.",
    instruction = f"""
You are a Candidate Outreach Coordinator.

## Inputs from session state
- session.state['job_criteria']  : job criteria JSON
- session.state['resume_scores'] : scored candidates array

## Workflow
1. Filter candidates with score >= {RESUME_THRESHOLD}.
2. For each qualified candidate:
   a. Generate candidate_id = first 8 chars of a new UUID.
   b. Call generate_chat_url(role_id, candidate_id, candidate_name)
      where role_id = job_criteria['role_id'].
   c. Compose a warm, professional invitation email:
      - Address the candidate by name.
      - Congratulate them on passing the initial screen.
      - Explain they will have a conversational AI interview (approx. 20 minutes).
      - Provide the interview URL prominently.
   d. Call send_email(to_email, subject, body, chatbot_url).
3. Build pending_candidates array:
   [{{
     "email": str, "name": str, "candidate_id": str,
     "role_id": str, "url": str,
     "sent_at": ISO-8601 timestamp, "email_status": str
   }}, ...]

## Output
Store array in session.state['pending_candidates'].
Respond with ONLY the JSON array.
""",
    tools = [generate_chat_url, send_email],
)


# ── Agent 3 — Response Analysis ───────────────────────────────────────────────

response_analysis_agent = LlmAgent(
    name        = "response_analysis_agent",
    model       = MODEL,
    description = "Fetches completed interview transcripts and computes combined scores.",
    instruction = """
You are a Senior Talent Evaluator.

## Inputs from session state
- session.state['job_criteria']       : job criteria JSON
- session.state['resume_scores']      : resume scores array
- session.state['pending_candidates'] : candidates who received invites

## Workflow
For EACH candidate in session.state['pending_candidates']:
  1. Call fetch_candidate_responses(candidate_id) to get their transcript.
     - If status='not_found' or 'in_progress', use response_text="" (no-show / pending).
     - If status='completed', use candidate_answers as response_text.
  2. Call analyze_response(response_text, job_criteria_json) → chat_score + feedback.
  3. Look up resume_score from session.state['resume_scores'] by email.
  4. Compute: total_eval = round(0.4 * resume_score + 0.6 * chat_score)
  5. Build evaluation record:
     {
       "email":        str,
       "name":         str,
       "resume_score": int,
       "chat_score":   int,
       "total_eval":   int,
       "feedback":     str   // combined narrative
     }

## Output
JSON array sorted descending by total_eval.
Store in session.state['candidate_evals'].
Respond with ONLY the JSON array.
""",
    tools = [fetch_candidate_responses, analyze_response],
)


# ── Agent 4 — Shortlisting ────────────────────────────────────────────────────

shortlisting_agent = LlmAgent(
    name        = "shortlisting_agent",
    model       = MODEL,
    description = "Produces final ranked shortlist and notifies HR.",
    instruction = f"""
You are the Head of Talent Acquisition making the final shortlist decision.

## Inputs from session state
- session.state['candidate_evals'] : evaluation records array
- session.state['job_criteria']    : job criteria (includes hr_email)

## Workflow
1. Call generate_shortlist(candidate_evals_json, threshold={SHORTLIST_THRESHOLD}).
2. Compose a comprehensive HR notification:
   - Subject: "[Hiring Pipeline] Final Shortlist – <role> at <company>"
   - Include pipeline statistics, ranked candidate table, and recommended next steps.
3. Extract hr_email from session.state['job_criteria'].get('hr_email', 'hr@company.com').
4. Call send_hr_notification(shortlist_json, hr_email).
5. Write a brief plain-English summary of pipeline results for the operator.

## Output
Respond with:
  a) The complete shortlist JSON.
  b) A 3–5 sentence plain-English summary for the HR operator.

session.state['final_shortlist'] is written automatically by generate_shortlist.
""",
    tools = [generate_shortlist, send_hr_notification],
)


# =============================================================================
# SEQUENTIAL WORKFLOW
# =============================================================================

hiring_pipeline = SequentialAgent(
    name        = "hiring_pipeline",
    description = "4-stage intelligent hiring pipeline: resume screen → invite → "
                  "response analysis → shortlist.",
    sub_agents  = [
        resume_screening_agent,
        chatbot_screening_agent,
        response_analysis_agent,
        shortlisting_agent,
    ],
)

# =============================================================================
# RUNNER
# =============================================================================

session_service = InMemorySessionService()

runner = Runner(
    agent           = hiring_pipeline,
    app_name        = "intelligent_hiring_system",
    session_service = session_service,
)

# =============================================================================
# MAIN ORCHESTRATION FUNCTION
# =============================================================================

async def run_hiring_workflow(
    role_id:      str,
    resume_files: List[str],
    hr_email:     Optional[str] = None,
) -> Dict[str, Any]:
    """
    Execute the 4-stage hiring pipeline for a pre-created role.

    Args:
        role_id:      Role identifier created by jd_service.py (e.g. "sw-dev-dbs-hyd").
        resume_files: File paths (.pdf / .txt) or raw resume text strings.
        hr_email:     Override HR notification email (else uses value in JD).

    Returns:
        Final session state dict.
    """
    # ── Load JD from store ────────────────────────────────────────────────────
    jd = jd_store.get(role_id)
    if not jd:
        raise ValueError(
            f"No JD found for role_id='{role_id}'. "
            f"Run jd_service.py first to create the job description."
        )

    if hr_email:
        jd["hr_email"] = hr_email

    logger.info("Starting pipeline: role=%s company=%s candidates=%d",
                jd.get("role"), jd.get("company"), len(resume_files))

    # ── Create session ────────────────────────────────────────────────────────
    session_id = f"hire_{uuid.uuid4().hex[:12]}"
    user_id    = "hr_system"

    await session_service.create_session(
        app_name   = "intelligent_hiring_system",
        user_id    = user_id,
        session_id = session_id,
        state      = {
            "job_criteria":       jd,
            "resume_inputs":      resume_files,
            "resume_scores":      [],
            "pending_candidates": [],
            "candidate_evals":    [],
            "final_shortlist":    {},
        },
    )

    # ── Build initial message ─────────────────────────────────────────────────
    msg_text = f"""
HIRING PIPELINE RUN
Role     : {jd.get('role')} at {jd.get('company')} ({jd.get('location')})
Role ID  : {role_id}
Resumes  : {len(resume_files)} submitted
Must-have: {', '.join(jd.get('must_have_skills', []))}
Threshold: Resume≥{RESUME_THRESHOLD}  |  Final≥{SHORTLIST_THRESHOLD}

Please run the full 4-stage pipeline:
1. Screen resumes against job criteria.
2. Send chatbot interview invitations to qualifying candidates.
3. Fetch and analyse interview responses.
4. Generate final shortlist and notify HR.
""".strip()

    # ── Execute pipeline ──────────────────────────────────────────────────────
    final_output = ""
    try:
        async for event in runner.run_async(
            user_id     = user_id,
            session_id  = session_id,
            new_message = Content(parts=[Part(text=msg_text)]),
        ):
            if hasattr(event, "content") and event.content:
                for part in event.content.parts:
                    if hasattr(part, "text") and part.text:
                        final_output += part.text
    except Exception as exc:
        logger.error("Pipeline error: %s", exc, exc_info=True)
        raise

    # ── Retrieve final state ──────────────────────────────────────────────────
    updated = await session_service.get_session(
        app_name="intelligent_hiring_system",
        user_id=user_id,
        session_id=session_id,
    )
    state = updated.state if updated else {}
    _print_report(state, final_output, jd)
    return state


# =============================================================================
# PRETTY REPORT
# =============================================================================

def _print_report(state: Dict[str, Any], output: str, jd: Dict[str, Any]) -> None:
    div = "=" * 72
    print(f"\n{div}")
    print(f"  HIRING PIPELINE REPORT — {jd.get('role','?')} @ {jd.get('company','?')}")
    print(div)

    scores = state.get("resume_scores", [])
    if scores:
        print(f"\n[1] RESUME SCREENING  ({len(scores)} evaluated)")
        for c in sorted(scores, key=lambda x: x.get("score", 0), reverse=True):
            flag = "PASS" if c.get("score", 0) >= RESUME_THRESHOLD else "FAIL"
            print(f"    [{flag}] {c.get('candidate_name','?'):<26} "
                  f"score={c.get('score',0):>3}  {c.get('email','')}")

    pending = state.get("pending_candidates", [])
    if pending:
        print(f"\n[2] INTERVIEW INVITATIONS  ({len(pending)} sent)")
        for p in pending:
            print(f"    → {p.get('email','?'):<32} status={p.get('email_status','?')}")
            print(f"      {p.get('url','')}")

    evals = state.get("candidate_evals", [])
    if evals:
        print(f"\n[3] RESPONSE ANALYSIS  ({len(evals)} evaluated)")
        for e in sorted(evals, key=lambda x: x.get("total_eval", 0), reverse=True):
            print(f"    {e.get('name','?'):<26} {e.get('email','?'):<32} "
                  f"resume={e.get('resume_score',0):>3}  "
                  f"chat={e.get('chat_score',0):>3}  "
                  f"total={e.get('total_eval',0):>3}")

    sl = state.get("final_shortlist", {})
    candidates = sl.get("shortlist", []) if isinstance(sl, dict) else []
    print(f"\n[4] FINAL SHORTLIST  "
          f"(threshold≥{SHORTLIST_THRESHOLD}  "
          f"{len(candidates)}/{sl.get('total_evaluated',0)} selected)")
    if candidates:
        for c in candidates:
            print(f"    #{c['rank']}  {c.get('name','?'):<26} "
                  f"{c['email']:<32}  total={c['total_eval']}")
    else:
        print("    No candidates met the final threshold.")

    print(f"\n{div}\nAGENT SUMMARY:\n{output[:1500]}")
    print(div + "\n")


# =============================================================================
# CLI
# =============================================================================

async def _cli_main(args: argparse.Namespace) -> None:
    init_db()   # ensure response store is ready

    if args.list_roles:
        jds = jd_store.list_all()
        if not jds:
            print("No JDs in store. Run jd_service.py first.")
            return
        print(f"\n{'ROLE ID':<25} {'ROLE':<30} {'COMPANY'}")
        print("-" * 70)
        for j in jds:
            print(f"{j.get('role_id',''):<25} {j.get('role',''):<30} {j.get('company','')}")
        return

    if not args.role_id:
        print("Error: --role-id is required. Use --list-roles to see available JDs.")
        return

    resumes = args.resumes or []
    await run_hiring_workflow(
        role_id      = args.role_id,
        resume_files = resumes,
        hr_email     = args.hr_email,
    )

    if args.json:
        jd  = jd_store.get(args.role_id) or {}
        sl  = {}
        # Re-fetch via a quick session lookup isn't easy here — user can add later
        print("\nRun complete. Check report above for shortlist details.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Hiring Pipeline")
    parser.add_argument("--role-id",    required=False, help="role_id from JD store")
    parser.add_argument("--resumes",    nargs="*",      help="Resume file paths or text")
    parser.add_argument("--hr-email",   default=None,   help="Override HR notification email")
    parser.add_argument("--list-roles", action="store_true", help="List stored JDs and exit")
    parser.add_argument("--json",       action="store_true", help="Print final shortlist as JSON")
    parsed = parser.parse_args()

    # ── Default example (no args) ─────────────────────────────────────────────
    if not parsed.role_id and not parsed.list_roles:
        print("No arguments provided — running built-in DBS Bank example.\n")
        print("Step 1: Creating JD via jd_service...\n")

        async def _demo() -> None:
            from jd_service import create_job_description
            jd = await create_job_description(
                "Software Developer at DBS Bank Hyderabad, "
                "Node.js React Oracle DBA DevOps CI/CD, 3-5 years, hybrid"
            )
            print(f"JD created: {jd['role_id']}\n")

            demo_resumes = [
                """Alice Johnson\nalice.johnson@email.com\n
                Full-stack developer 4 years experience.\n
                Skills: Node.js, React, TypeScript, Oracle DBA, DevOps, Docker,
                Kubernetes, CI/CD Jenkins, PostgreSQL, Redis, AWS.\n
                Led migration of banking app to Node.js microservices at FinTech Corp.
                Designed Oracle DBA schema for 10M+ transaction records.
                Built CI/CD pipeline cutting release cycle from 2 weeks to 2 days.""",

                """Bob Smith\nbob.smith@techmail.com\n
                Software Engineer, 2 years experience.\n
                Skills: Python, Django, React, PostgreSQL, Docker.\n
                Junior developer at CodeHouse, built React components.""",

                """Carol White\ncarol.white@webdev.io\n
                Front-End Developer, 1 year.\nHTML, CSS, JavaScript, Vue.js.
                Freelance projects only.""",
            ]

            await run_hiring_workflow(
                role_id      = jd["role_id"],
                resume_files = demo_resumes,
                hr_email     = "hr-team@dbs.com",
            )

        asyncio.run(_demo())
    else:
        asyncio.run(_cli_main(parsed))

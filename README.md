# ADK Hiring Agents

An intelligent, end-to-end hiring pipeline built on **Google ADK (Agent Development Kit)** and **Gemini 2.0**. Five specialised LLM agents handle the full recruitment lifecycle — from parsing a job description to delivering a ranked shortlist — with a real-time conversational interview experience powered by an ADK agent served over WebSockets.

---

## Table of Contents

- [Architecture](#architecture)
- [File Structure](#file-structure)
- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [Configuration](#configuration)
- [How to Use the Workflow](#how-to-use-the-workflow)
  - [Step 1 — Create a Job Description](#step-1--create-a-job-description)
  - [Step 2 — Start the Interview Server](#step-2--start-the-interview-server)
  - [Step 3 — Run the Hiring Pipeline](#step-3--run-the-hiring-pipeline)
  - [Step 4 — Monitor Results](#step-4--monitor-results)
- [The Conversational Interview Experience](#the-conversational-interview-experience)
- [Agent Breakdown](#agent-breakdown)
- [Data Flow](#data-flow)
- [Scoring Logic](#scoring-logic)
- [Prompt 1 — Build This Workflow with Claude Code](#prompt-1--build-this-workflow-with-claude-code)
- [Prompt 2 — Convert to Event-Driven Architecture with Claude Code](#prompt-2--convert-to-event-driven-architecture-with-claude-code)
- [Architectural Limitations and Future Direction](#architectural-limitations-and-future-direction)
- [Environment Variables Reference](#environment-variables-reference)

---

## Architecture

```
                    ┌─────────────────────────────────────────────────────┐
                    │               Three Independent Services             │
                    └─────────────────────────────────────────────────────┘

  ┌──────────────────────┐     ┌─────────────────────────┐     ┌───────────────────────┐
  │   jd_service.py      │     │ screening_chat_server.py│     │  hiring_workflow.py   │
  │                      │     │                         │     │                       │
  │  HR runs once        │     │  Runs continuously      │     │  HR runs when ready   │
  │  per role            │     │  (candidates connect    │     │  to shortlist         │
  │                      │     │   any time)             │     │                       │
  │  LlmAgent parses     │     │  ADK LlmAgent conducts  │     │  SequentialAgent      │
  │  HR text → JSON JD   │     │  conversational         │     │  (4 agents):          │
  │                      │     │  interview via          │     │  1. Resume Screen     │
  │  Saves to            │     │  WebSocket + chat UI    │     │  2. Send Invites      │
  │  jd_store.json ──────┼────►│                         │     │  3. Analyse Responses │
  │                      │     │  Saves transcripts to   │     │  4. Shortlist + HR    │
  └──────────────────────┘     │  interview_responses.db─┼────►│                       │
                               └─────────────────────────┘     └───────────────────────┘

                    ┌─────────────────────────────────────────────────────┐
                    │                  Shared Data Layer                   │
                    │   jd_store.json          interview_responses.db      │
                    │   question_bank.json     (SQLite)                    │
                    └─────────────────────────────────────────────────────┘
```

### Key Design Decision: Why Three Separate Services?

The pipeline stages operate on **different timescales**:

| Stage | Timescale |
|---|---|
| JD creation | Once per role (minutes) |
| Resume screening | Minutes after resume arrives |
| Interview collection | Days (candidates respond in their own time) |
| Shortlisting | When enough data exists (days to weeks later) |

Coupling all stages in a single run would mean the analysis agent always sees empty transcripts. The services are decoupled so each runs when its data is ready.

---

## File Structure

```
ADK_Hiring_Agents/
│
├── hiring_workflow.py          Main 4-agent pipeline (SequentialAgent)
├── jd_service.py               Standalone JD creation CLI and LlmAgent
├── screening_chat_server.py    FastAPI server + ADK conversational interviewer
│
├── jd_store.py                 JDStore class — JSON-file-backed JD persistence
├── response_store.py           SQLite helpers for interview transcripts
├── question_bank.json          Skill-keyed interview question bank (20+ skills)
│
├── requirements.txt            Python dependencies
└── README.md                   This file
```

**Generated at runtime (not committed):**
```
jd_store.json               Created by jd_service.py — persists job descriptions
interview_responses.db      Created by screening_chat_server.py — stores transcripts
```

---

## Prerequisites

- Python 3.11 or later
- A Google AI / Gemini API key ([get one here](https://aistudio.google.com))
- A Gmail account with an App Password for SMTP (optional — emails are skipped gracefully if not set)
- Git

---

## Installation

```bash
# Clone the repository
git clone https://github.com/PavanGupta-13/ADK_Hiring_Agents.git
cd ADK_Hiring_Agents

# Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
```

---

## Configuration

Copy the example env file and fill in your credentials:

```bash
cp .env.example .env
```

`.env.example`:
```env
# Required
GOOGLE_API_KEY=your-gemini-api-key-here

# Email (optional — invites are skipped gracefully if not set)
SMTP_USER=you@gmail.com
SMTP_PASS=your-gmail-app-password

# Defaults (change if needed)
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
CHAT_SERVER_BASE=http://localhost:8080
CHAT_SERVER_PORT=8080
ADK_MODEL=gemini-2.0-flash-exp

# Scoring thresholds
RESUME_THRESHOLD=70
SHORTLIST_THRESHOLD=80
```

> **Gmail App Password:** In your Google Account go to Security → 2-Step Verification → App Passwords. Generate one for "Mail".

---

## How to Use the Workflow

The workflow runs in three terminal windows. Follow the steps in order.

---

### Step 1 — Create a Job Description

HR runs this **once per role**, independently of the hiring pipeline.

```bash
python jd_service.py --input "Software Developer at DBS Bank Hyderabad, \
  Node.js React Oracle DBA DevOps CI/CD, 3-5 years experience, hybrid"
```

**Output:**
```json
{
  "role": "Software Developer",
  "company": "DBS Bank",
  "location": "Hyderabad",
  "must_have_skills": ["node.js", "react", "oracle dba"],
  "nice_to_have_skills": ["devops", "ci/cd"],
  "experience_years": "3-5",
  "seniority": "mid",
  "work_model": "hybrid",
  "role_id": "sw-dev-dbs-hyd",
  "hr_email": "hr@company.com"
}
✓ Saved as role_id: sw-dev-dbs-hyd
```

**Other JD service commands:**
```bash
# List all stored JDs
python jd_service.py --list

# Delete a JD
python jd_service.py --delete sw-dev-dbs-hyd
```

---

### Step 2 — Start the Interview Server

Open a **dedicated terminal** and keep it running.

```bash
python screening_chat_server.py
```

```
INFO  Screening Chat Server started — DB initialised
INFO  Uvicorn running on http://0.0.0.0:8080
```

The server exposes:

| Endpoint | Purpose |
|---|---|
| `GET /screen/{role_id}/{candidate_id}?name=...` | Candidate interview chat page |
| `WS /ws/{role_id}/{candidate_id}?name=...` | WebSocket — ADK interview agent |
| `GET /api/responses/{candidate_id}` | Fetch transcript (used by pipeline) |
| `GET /api/completed/{role_id}` | List completed interviews |
| `GET /health` | Health check |

---

### Step 3 — Run the Hiring Pipeline

Once candidates have completed their interviews, run the pipeline from a **new terminal**.

```bash
# With real resume files
python hiring_workflow.py \
  --role-id sw-dev-dbs-hyd \
  --resumes resume_alice.pdf resume_bob.txt resume_carol.pdf \
  --hr-email hr-team@dbs.com

# Run the built-in demo (no files needed)
python hiring_workflow.py
```

**What the pipeline does:**

1. **Resume Screening** — Parses each resume, scores against JD criteria (0–100), filters above threshold (default 70)
2. **Chatbot Screening** — Generates unique interview URLs, sends personalised invitation emails
3. **Response Analysis** — Fetches completed transcripts from SQLite, scores chat quality (0–100), computes combined score
4. **Shortlisting** — Applies final threshold (default 80), ranks candidates, emails HR

---

### Step 4 — Monitor Results

**Pipeline report printed to terminal:**
```
════════════════════════════════════════════════════════════════════════
  HIRING PIPELINE REPORT — Software Developer @ DBS Bank
════════════════════════════════════════════════════════════════════════

[1] RESUME SCREENING  (3 evaluated)
    [PASS] Alice Johnson           score= 88  alice.johnson@email.com
    [PASS] Bob Smith               score= 72  bob.smith@techmail.com
    [FAIL] Carol White             score= 31  carol.white@webdev.io

[2] INTERVIEW INVITATIONS  (2 sent)
    → alice.johnson@email.com      status=sent
      http://localhost:8080/screen/sw-dev-dbs-hyd/a3f1c92b?name=Alice+Johnson
    → bob.smith@techmail.com       status=sent
      http://localhost:8080/screen/sw-dev-dbs-hyd/d4e8f021?name=Bob+Smith

[3] RESPONSE ANALYSIS  (2 evaluated)
    Alice Johnson   alice.johnson@email.com   resume= 88  chat= 84  total= 86
    Bob Smith       bob.smith@techmail.com    resume= 72  chat= 41  total= 54

[4] FINAL SHORTLIST  (threshold≥80, 1/2 selected)
    #1  Alice Johnson   alice.johnson@email.com   total=86
```

**Check API health and completed interviews:**
```bash
curl http://localhost:8080/health
curl http://localhost:8080/api/completed/sw-dev-dbs-hyd
curl http://localhost:8080/api/responses/a3f1c92b
```

---

## The Conversational Interview Experience

When a candidate clicks their unique URL, they see a professional chat interface. The ADK `screening_interviewer_agent` conducts the interview:

```
┌─────────────────────────────────────────────────────┐
│  Technical Interview — Software Developer           │
│  DBS Bank  ·  Candidate: Alice Johnson          🟢  │
├─────────────────────────────────────────────────────┤
│                                                     │
│  AI  Hello Alice! I'm Alex, a senior hiring        │
│      manager at DBS Bank. Today we'll have a       │
│      brief technical conversation for the          │
│      Software Developer role. Let's begin!         │
│                                                     │
│      Walk me through how Node.js handles           │
│      concurrency — what is the event loop and      │
│      why does it matter for banking APIs?          │
│                                                     │
│                      Node.js uses a single-threaded│
│                      event loop with non-blocking  │
│                      I/O. In banking APIs this     │
│                      matters because...        A   │
│                                                     │
│  AI  That's a clear explanation! Moving on —      │
│      Describe a project where you used Oracle DBA. │
│                                                     │
├─────────────────────────────────────────────────────┤
│  Type your response here…                      ➤   │
└─────────────────────────────────────────────────────┘
```

**Interview agent behaviour:**
- Asks questions from the question bank, one at a time
- Asks a single follow-up if an answer is under 25 words
- Never goes off-script or discusses compensation
- Calls `complete_interview()` tool after the final answer, which saves the transcript and closes the session
- ADK session state injection: `{role}`, `{company}`, `{candidate_name}`, `{questions_formatted}` are resolved per-candidate at runtime

---

## Agent Breakdown

| Agent | Model | Tools | Reads from State | Writes to State |
|---|---|---|---|---|
| `job_role_creation_agent` | gemini-2.0-flash-exp | None | — | `job_criteria` |
| `resume_screening_agent` | gemini-2.0-flash-exp | `parse_resume`, `compute_match_score` | `job_criteria`, `resume_inputs` | `resume_scores` |
| `chatbot_screening_agent` | gemini-2.0-flash-exp | `generate_chat_url`, `send_email` | `job_criteria`, `resume_scores` | `pending_candidates` |
| `response_analysis_agent` | gemini-2.0-flash-exp | `fetch_candidate_responses`, `analyze_response` | `job_criteria`, `resume_scores`, `pending_candidates` | `candidate_evals` |
| `shortlisting_agent` | gemini-2.0-flash-exp | `generate_shortlist`, `send_hr_notification` | `candidate_evals`, `job_criteria` | `final_shortlist` |
| `screening_interviewer_agent` | gemini-2.0-flash-exp | `complete_interview` | Session state (per-candidate) | `interview_complete`, `transcript_summary` |

---

## Data Flow

```
HR text input
      │
      ▼
jd_service.py ──────────────────────────────────► jd_store.json
                                                        │
Resume files ──► resume_screening_agent                 │
                    │ parse_resume()                     │
                    │ compute_match_score()              │
                    ▼                                    │
              session['resume_scores']                   │
                    │                                    │
                    ▼                                    │
          chatbot_screening_agent ◄─────────────────────┘
                    │ generate_chat_url()
                    │ send_email() ──────────────────────► Candidate inbox
                    ▼                                              │
          session['pending_candidates']                            │
                                                                   │
Candidate clicks URL ──────────────────────────────────────────── ┘
      │
      ▼
screening_chat_server.py
  ADK screening_interviewer_agent (WebSocket)
  Complete interview ──────────────────────────► interview_responses.db
                                                         │
                                                         │
response_analysis_agent ◄────────────────────────────── ┘
      │ fetch_candidate_responses()
      │ analyze_response()
      ▼
session['candidate_evals']
      │
      ▼
shortlisting_agent
      │ generate_shortlist()
      │ send_hr_notification() ──────────────────────────► HR inbox
      ▼
session['final_shortlist']
```

---

## Scoring Logic

### Resume Score (0–100)

| Dimension | Points | Method |
|---|---|---|
| Must-have skills matched | 0–50 | `(matched / total) × 50` |
| Nice-to-have skills matched | 0–20 | `(matched / total) × 20` |
| Experience in required range | 0–20 | In range→20, over→15, 1yr under→10, else 0 |
| Valid email present | 0–10 | Regex check |

### Chat Score (0–100)

| Dimension | Points | Method |
|---|---|---|
| Skill keyword relevance | 0–40 | Skills mentioned in response |
| Response depth | 0–30 | Word count: ≥300→30, ≥150→20, ≥75→12, else 5 |
| Confidence (action verbs) | 0–15 | Count of: led, built, designed, deployed, etc. |
| Concrete examples | 0–15 | Count of: "for example", "project", "% improvement", etc. |

### Combined Score

```
total_eval = round(0.4 × resume_score + 0.6 × chat_score)
```

Chat performance is weighted higher (60%) as a proxy for communication quality and depth of knowledge.

### Thresholds

| Gate | Default | Override |
|---|---|---|
| Resume → invitation | ≥ 70 | `RESUME_THRESHOLD` env var |
| Final shortlist | ≥ 80 | `SHORTLIST_THRESHOLD` env var |

---

## Prompt 1 — Build This Workflow with Claude Code

Use this prompt in a fresh **Claude Code** session to rebuild the entire system from scratch.

<details>
<summary>Click to expand the full Claude Code prompt</summary>

```
Build a production-ready intelligent hiring pipeline using Google ADK (Python).
The system has three independently runnable services and a shared data layer.
Work through each component in order, write all files, then verify the full
run-through works with the built-in demo data.

═══════════════════════════════════════════════════════════════
SYSTEM OVERVIEW
═══════════════════════════════════════════════════════════════

Three services, two shared stores:

  jd_service.py              Standalone CLI — HR creates job descriptions
  screening_chat_server.py   FastAPI server — ADK agent conducts interviews
  hiring_workflow.py         Pipeline CLI  — screens, invites, analyses, shortlists

Shared data layer:
  jd_store.json              JSON file — persists JDs keyed by role_id
  interview_responses.db     SQLite     — stores candidate interview transcripts

Supporting modules:
  jd_store.py                JDStore class (read/write jd_store.json)
  response_store.py          SQLite helpers (read/write interview_responses.db)
  question_bank.json         Skill-keyed question bank for interview generation

═══════════════════════════════════════════════════════════════
TECH STACK
═══════════════════════════════════════════════════════════════

Runtime:      Python 3.11+
ADK:          google-adk>=1.0.0  (google.adk.agents, .runners, .sessions, .tools, .types)
LLM:          gemini-2.0-flash-exp  (env var ADK_MODEL to override)
Web server:   fastapi>=0.111.0 + uvicorn[standard]>=0.29.0
WebSocket:    built into FastAPI (starlette)
DB:           sqlite3 (stdlib — no extra install)
PDF parsing:  pdfplumber (primary), PyMuPDF/fitz (fallback)
Email:        smtplib + email.mime (stdlib)
Env config:   python-dotenv

requirements.txt must pin:
  google-adk>=1.0.0
  google-generativeai>=0.8.0
  fastapi>=0.111.0
  uvicorn[standard]>=0.29.0
  websockets>=12.0
  pdfplumber>=0.11.0
  PyMuPDF>=1.24.0
  python-dotenv>=1.0.0

═══════════════════════════════════════════════════════════════
ENV VARS  (load via python-dotenv from .env)
═══════════════════════════════════════════════════════════════

GOOGLE_API_KEY      required — Gemini API key
SMTP_USER           Gmail sender address
SMTP_PASS           Gmail app-password
SMTP_HOST           default smtp.gmail.com
SMTP_PORT           default 587
CHAT_SERVER_BASE    default http://localhost:8080
CHAT_SERVER_PORT    default 8080
ADK_MODEL           default gemini-2.0-flash-exp
RESUME_THRESHOLD    default 70
SHORTLIST_THRESHOLD default 80
JD_STORE_PATH       default ./jd_store.json
RESPONSE_DB_PATH    default ./interview_responses.db

═══════════════════════════════════════════════════════════════
FILE 1 — question_bank.json
═══════════════════════════════════════════════════════════════

JSON object. Top-level keys are skill names in lowercase.
Each key maps to a list of 2-3 interview questions ordered easy to hard.
Cover these skills at minimum:
  node.js / nodejs, react, oracle / oracle dba, devops, docker,
  kubernetes / k8s, python, typescript, javascript, aws,
  postgresql / postgres, kafka, terraform, java, go / golang,
  redis, graphql, microservices, ci/cd

Special key "generic" holds 5 role-agnostic questions that are always
appended last (career intro, hardest challenge, learning habits,
ambiguous decision-making, salary/start date).

═══════════════════════════════════════════════════════════════
FILE 2 — jd_store.py
═══════════════════════════════════════════════════════════════

Class JDStore backed by a JSON file at JD_STORE_PATH.
Methods: save(jd: dict) -> str, get(role_id: str) -> dict|None,
         list_all() -> list, delete(role_id: str) -> bool,
         exists(role_id: str) -> bool, __len__.
save() must raise ValueError if jd has no role_id.
Module-level singleton: jd_store = JDStore()

═══════════════════════════════════════════════════════════════
FILE 3 — response_store.py
═══════════════════════════════════════════════════════════════

SQLite store for interview transcripts.
Table: transcripts
  candidate_id TEXT PK, role_id TEXT, candidate_name TEXT,
  status TEXT DEFAULT 'in_progress', transcript_json TEXT DEFAULT '[]',
  summary TEXT, started_at TEXT, completed_at TEXT

Functions:
  init_db(path)
  upsert_transcript(candidate_id, role_id, candidate_name, messages,
                    status, summary, path)
    messages = [{"role": "agent"|"candidate", "text": str}, ...]
  get_transcript(candidate_id, path) -> dict|None
    Returns: candidate_id, role_id, candidate_name, status,
             messages, full_text, candidate_answers, summary,
             started_at, completed_at
  list_completed(role_id=None, path) -> list

═══════════════════════════════════════════════════════════════
FILE 4 — jd_service.py
═══════════════════════════════════════════════════════════════

Standalone LlmAgent that converts free-form HR text into structured JSON.
Has its own InMemorySessionService and Runner (NOT part of SequentialAgent).

Agent name: job_role_creation_agent
Model: MODEL env var
Tools: none (pure LLM reasoning)

Instruction must produce ONLY this JSON schema (no fences, no prose):
{
  role, company, location,
  must_have_skills [3-5 items],
  nice_to_have_skills,
  experience_years (e.g. "3-5" or "5+"),
  seniority ("junior"|"mid"|"senior"|"lead"),
  work_model ("onsite"|"hybrid"|"remote"),
  role_id (kebab-case, max 20 chars, e.g. "sw-dev-dbs-hyd"),
  hr_email (if mentioned, else "hr@company.com")
}

Seniority rule: <2y->junior, 2-5y->mid, 6-9y->senior, 10+->lead.

Async function: create_job_description(hr_input: str) -> dict
  Runs the agent, parses JSON from response (strip markdown fences first),
  ensures role_id exists (generate from role+company+location slugs if missing),
  saves to jd_store, returns dict.

CLI via argparse:
  python jd_service.py --input "..."   creates JD, prints JSON
  python jd_service.py --list          table of all stored JDs
  python jd_service.py --delete ROLE_ID

═══════════════════════════════════════════════════════════════
FILE 5 — screening_chat_server.py
═══════════════════════════════════════════════════════════════

FastAPI + ADK conversational interviewer.

QUESTION SELECTION (function _build_questions(jd) -> list[str]):
  - Up to 3 questions: one from question_bank per must_have_skill
  - Up to 1 question: first nice_to_have skill
  - Always append 2 questions sampled from question_bank["generic"]
  - Cap at 7 questions total
  - Fallback if skill not in bank: "Describe a project where you used {skill}."

ADK TOOL — complete_interview(transcript_summary: str, tool_context):
  Sets tool_context.state["interview_complete"] = True
  Sets tool_context.state["transcript_summary"] = transcript_summary
  Returns confirmation string.

LlmAgent: screening_interviewer_agent
  Instruction uses {key} placeholders resolved from session.state:
    {role}, {company}, {candidate_name}, {interviewer_name},
    {questions_formatted}, {total_questions}
  Protocol rules (embed in instruction):
    1. Warm greeting + introduce self, then immediately ask Q1.
    2. One question at a time. One follow-up if answer <25 words.
    3. No follow-up more than once per question.
    4. Stay on script. Redirect compensation questions politely.
    5. After final question answered, thank candidate, explain next steps,
       call complete_interview tool with 2-3 sentence summary.
    6. Do not reveal scores or compare to other candidates.

Session state seeded per candidate:
  role, company, candidate_name, interviewer_name="Alex",
  questions_formatted (numbered list string),
  total_questions (str),
  interview_complete=False, transcript_summary=""

FASTAPI ROUTES:
  GET  /screen/{role_id}/{candidate_id}?name=...
    Load JD from jd_store. If not found -> 404.
    If transcript exists with status=completed -> serve completion HTML.
    Otherwise -> serve chat HTML page.

  WS   /ws/{role_id}/{candidate_id}?name=...
    Accept connection.
    Create or reuse ADK session.
    Opening turn: send "[INTERVIEW_START] Please begin." to agent, stream response.
    Loop: receive candidate JSON {"type":"message","text":"..."} ->
          run agent turn -> stream chunks as {"type":"agent_chunk","text":"..."} ->
          send {"type":"agent_done"} when turn complete ->
          check session.state["interview_complete"] ->
          if complete: save transcript, send {"type":"complete"}, break.
    On WebSocketDisconnect: save partial transcript with status=in_progress.

  GET  /api/responses/{candidate_id}
    Return get_transcript(candidate_id) or 404.

  GET  /api/completed/{role_id}
    Return list_completed(role_id=role_id).

  GET  /health
    Return {"status":"ok","jds_loaded":len(jd_store)}.

HTML CHAT INTERFACE (inline Python string, use __PLACEHOLDER__ style
to avoid conflict with JS/CSS curly braces):
  Professional chat UI with:
  - Header: role name, company, candidate name, animated green status dot
  - Scrollable message area with agent (blue avatar "AI") and
    candidate (teal avatar, first initial) bubbles
  - Animated three-dot typing indicator shown while agent is responding
  - Textarea input (Enter to send, Shift+Enter for newline, auto-resize)
  - Send button (arrow icon, disabled while agent is typing)
  - Character counter appears when <300 chars remaining (max 3000)
  - Completion banner slides in when interview is done, input area hides
  - WebSocket reconnect message if connection drops
  Placeholders to replace: __ROLE__, __COMPANY__, __COMPANY_INITIAL__,
    __CANDIDATE_NAME__, __ROLE_ID__, __CANDIDATE_ID__, __WS_HOST__

COMPLETION HTML (separate simpler template):
  Centered card with checkmark, "Interview Complete", thank-you message.

Entry point: uvicorn screening_chat_server:app, port CHAT_SERVER_PORT,
  workers=1 (InMemorySessionService must not be split across workers),
  call init_db() on startup.

═══════════════════════════════════════════════════════════════
FILE 6 — hiring_workflow.py
═══════════════════════════════════════════════════════════════

4-agent SequentialAgent pipeline. JD creation is NOT included here.

TOOLS TO IMPLEMENT:

1. parse_resume(resume_path_or_text, tool_context) -> str (JSON)
   Read file (.pdf via pdfplumber->fitz fallback, .txt plain) or raw text.
   Extract: name (first 2-4 capitalised words, no digits),
   email (regex), skills (match against vocab set of 40+ tech tokens),
   experience (max years figure from regex \b(\d{1,2})\+?\s*years?\b).
   Return: {name, email, skills, experience, raw_text (first 3000 chars)}.

2. compute_match_score(job_criteria_json, resume_parsed_json, tool_context) -> str (JSON)
   4-axis scoring:
     Must-have skills  50pts  (matched/total * 50)
     Nice-to-have      20pts  (matched/total * 20)
     Experience        20pts  (in range->20, over->15, 1yr under->10, else 0)
     Valid email       10pts
   Return: {score: int 0-100, reasons: [str]}.

3. generate_chat_url(role_id, candidate_id, candidate_name, tool_context) -> str (JSON)
   Build: {CHAT_SERVER_BASE}/screen/{role_id}/{candidate_id}?name={url_encoded_name}
   Return: {url: str}.

4. send_email(to_email, subject, body, chatbot_url, tool_context) -> str (JSON)
   Validate email regex. If SMTP_USER/PASS not set -> return status=skipped.
   Send via smtplib STARTTLS, 3-attempt exponential backoff (2s, 4s, 8s).
   Return: {status: "sent"|"failed"|"skipped", message: str}.

5. fetch_candidate_responses(candidate_id, tool_context) -> str (JSON)
   Call get_transcript(candidate_id) from response_store.
   Return: {status, candidate_answers, full_text, summary}.

6. analyze_response(response_text, job_criteria_json, tool_context) -> str (JSON)
   4-axis scoring (40+30+15+15 = 100pts):
     Skill relevance, depth (word count), action verbs, concrete examples.
   Return: {chat_score: int, feedback: str}.

7. generate_shortlist(candidate_evals_json, threshold, tool_context) -> str (JSON)
   Filter >= threshold, sort descending, add rank.
   Write to tool_context.state["final_shortlist"].
   Return: {shortlist, total_evaluated, total_shortlisted}.

8. send_hr_notification(shortlist_json, hr_email, tool_context) -> str (JSON)
   Format table + JSON body, delegate to send_email.

AGENTS: resume_screening_agent, chatbot_screening_agent,
        response_analysis_agent, shortlisting_agent
SequentialAgent: hiring_pipeline with all 4 sub_agents.
Runner: app_name="intelligent_hiring_system", InMemorySessionService.

async def run_hiring_workflow(role_id, resume_files, hr_email=None):
  Load JD from jd_store. Raise ValueError if not found.
  Create session. Run pipeline. Print report. Return state.

CLI: --role-id, --resumes, --hr-email, --list-roles, --json flags.
If no args: run built-in DBS Bank demo.

═══════════════════════════════════════════════════════════════
DEMO DATA (used when no CLI args provided)
═══════════════════════════════════════════════════════════════

HR input: "Software Developer at DBS Bank Hyderabad,
  Node.js React Oracle DBA DevOps CI/CD, 3-5 years, hybrid"

3 inline resumes:
  Alice Johnson (strong): Node.js React Oracle DBA DevOps Docker K8s CI/CD, 4yr
  Bob Smith (partial):    Python Django React PostgreSQL Docker, 2yr
  Carol White (weak):     HTML CSS JavaScript Vue.js, 1yr freelance

Chatbot responses: alice gives 200+ word detailed response,
  bob gives 50 word vague response.

═══════════════════════════════════════════════════════════════
IMPLEMENTATION ORDER
═══════════════════════════════════════════════════════════════

1. requirements.txt
2. .env.example
3. question_bank.json
4. jd_store.py
5. response_store.py
6. jd_service.py
7. screening_chat_server.py
8. hiring_workflow.py

After writing: verify imports, check ToolContext param naming,
confirm HTML uses __PLACEHOLDER__ not {} style, run import check,
run demo with no args and confirm Alice passes both screens.

KNOWN PITFALLS:
- ToolContext must be last param named exactly tool_context
- screening_chat_server.py must run workers=1
- send_email returns status=skipped (not error) when SMTP absent
- No circular imports between jd_store, response_store, and the services
```

</details>

---

## Prompt 2 — Convert to Event-Driven Architecture with Claude Code

Use this prompt **after Prompt 1** to convert the sequential pipeline into a reactive event-driven state machine. The sequential pipeline remains intact and runnable alongside the new architecture.

<details>
<summary>Click to expand the full Claude Code prompt</summary>

```
The current hiring pipeline in this workspace uses a SequentialAgent that runs
once end-to-end. The architectural problem: resume screening takes minutes but
interview collection takes days — they cannot be coupled in a single sequential
run. Convert the architecture to an event-driven state machine where each stage
fires reactively when its trigger condition is met.

Do not delete any existing files. Add new files and modify existing ones.

═══════════════════════════════════════════════════════════════
CONCEPTUAL CHANGE
═══════════════════════════════════════════════════════════════

BEFORE (sequential, one-shot):
  run_hiring_workflow() -> [screen all] -> [invite all] -> [analyse all] -> [shortlist]
  Problem: Agent 3 runs immediately after Agent 2. No time for candidates
  to complete interviews. Everyone scores 0 on chat.

AFTER (event-driven, reactive):
  Each candidate progresses independently through a state machine.

  States: APPLIED -> SCREENED -> INVITED -> INTERVIEWED -> SHORTLISTED
                   |                                     |
                   REJECTED                              REJECTED

  Event -> Agent mapping:
    resume_received       -> ScreeningAgent
    candidate_screened    -> InvitationAgent
    interview_completed   -> AnalysisAgent
    shortlist_triggered   -> ShortlistingAgent  (manual or quota-based)
    any rejection         -> FeedbackAgent

═══════════════════════════════════════════════════════════════
NEW FILES TO CREATE
═══════════════════════════════════════════════════════════════

1. candidate_store.py
2. event_bus.py
3. reactive_agents.py
4. pipeline_coordinator.py
5. pipeline_cli.py

═══════════════════════════════════════════════════════════════
FILE 1 — candidate_store.py
═══════════════════════════════════════════════════════════════

SQLite table: candidates
  candidate_id, role_id, name, email,
  state (APPLIED|SCREENED|INVITED|INTERVIEWED|SHORTLISTED|REJECTED),
  resume_score, chat_score, total_eval,
  resume_reasons (JSON), feedback, chat_url, invite_status,
  applied_at, screened_at, invited_at, interviewed_at,
  shortlisted_at, rejected_at, rejection_reason

Separate table: blobs (candidate_id, resume_text)

Functions: init_db, create_candidate, get_candidate, get_resume_text,
  update_state(candidate_id, new_state, **kwargs) sets {state}_at=now,
  list_by_state(role_id, state), list_all(role_id),
  get_pipeline_stats(role_id) -> {state: count} dict.

Module singleton: candidate_store = CandidateStore()

═══════════════════════════════════════════════════════════════
FILE 2 — event_bus.py
═══════════════════════════════════════════════════════════════

Async event bus using asyncio.Queue.

@dataclass Event: type, candidate_id, role_id, payload, created_at

Constants: RESUME_RECEIVED, CANDIDATE_SCREENED, CANDIDATE_REJECTED,
  INVITATION_SENT, INTERVIEW_COMPLETED, SHORTLIST_TRIGGERED, SHORTLIST_COMPLETE

Class EventBus:
  subscribe(event_type, async_handler)
  async publish(event)
  async run() — loop: dequeue, call handlers, task_done
  async stop()
  Helper methods: publish_resume_received, publish_interview_completed,
    publish_shortlist_trigger

Module singleton: event_bus = EventBus()

═══════════════════════════════════════════════════════════════
FILE 3 — reactive_agents.py
═══════════════════════════════════════════════════════════════

5 standalone LlmAgents, each with own Runner + InMemorySessionService.
Each handles ONE candidate per invocation.
Import tools from hiring_workflow.py (parse_resume, compute_match_score,
  generate_chat_url, send_email, fetch_candidate_responses, analyze_response,
  generate_shortlist, send_hr_notification).

Agent A — screening_agent + handle_resume_received(event)
  Tools: parse_resume, compute_match_score
  Input message JSON: {candidate_id, role_id, resume_text, job_criteria_json}
  Output JSON: {candidate_id, name, email, score, reasons, decision: PASS|REJECT}
  Handler: update candidate state to SCREENED or REJECTED, publish event.

Agent B — invitation_agent + handle_candidate_screened(event)
  Tools: generate_chat_url, send_email
  Input: {candidate_id, role_id, name, email, job_criteria_json}
  Output: {candidate_id, url, email_status}
  Handler: update state to INVITED, publish INVITATION_SENT.

Agent C — analysis_agent + handle_interview_completed(event)
  Tools: fetch_candidate_responses, analyze_response
  Input: {candidate_id, role_id, resume_score, job_criteria_json}
  Output: {candidate_id, chat_score, total_eval, feedback, response_status}
  Handler: update state to INTERVIEWED.

Agent D — shortlisting_agent + handle_shortlist_triggered(event)
  Tools: generate_shortlist, send_hr_notification
  Input: {role_id, candidate_evals_json, job_criteria_json, threshold, hr_email}
  Handler: update shortlisted candidates state, publish SHORTLIST_COMPLETE.

Agent E — feedback_agent + handle_candidate_rejected(event)
  Tools: send_email
  Writes warm rejection email. Does not reveal score.

Wire all handlers via event_bus.subscribe() at module bottom.
All handlers must wrap body in try/except — one failure must not stop others.
Each handler creates a fresh ADK session (new session_id per invocation).

═══════════════════════════════════════════════════════════════
FILE 4 — pipeline_coordinator.py
═══════════════════════════════════════════════════════════════

async def start():
  Import reactive_agents (registers handlers). init_db(). Start event_bus.run()
  as asyncio background task.

async def stop():
  await event_bus.stop()

async def submit_resume(role_id, name, email, resume_text) -> str:
  Validate role exists. Generate candidate_id. create_candidate().
  publish_resume_received(). Return candidate_id.

async def notify_interview_complete(candidate_id) -> None:
  Validate candidate in INVITED state. publish_interview_completed().

async def trigger_shortlist(role_id, triggered_by="manual") -> None:
  Validate INTERVIEWED candidates exist. publish_shortlist_trigger().

def get_pipeline_status(role_id) -> dict:
  Return candidate_store.get_pipeline_stats(role_id).

═══════════════════════════════════════════════════════════════
FILE 5 — pipeline_cli.py
═══════════════════════════════════════════════════════════════

CLI subcommands:
  submit       --role-id --resume (path or text) [--name] [--email]
  submit-batch --role-id --resumes file1 file2 ...  (asyncio.gather)
  interview-done --candidate-id ID
  shortlist    --role-id ROLE_ID
  status       --role-id ROLE_ID  (prints state counts + candidate list)
  run-demo     Full end-to-end: create JD -> submit 3 resumes ->
               simulate Alice interview complete -> trigger shortlist ->
               print status

Pattern: async def main() -> start coordinator -> dispatch -> stop coordinator

═══════════════════════════════════════════════════════════════
MODIFY EXISTING FILES
═══════════════════════════════════════════════════════════════

screening_chat_server.py — add webhook:
  POST /webhook/interview-complete  body: {candidate_id: str}
  Calls notify_interview_complete(candidate_id) from coordinator.
  Wrap in try/except so server works standalone without coordinator.

  In WebSocket handler, after detecting interview_complete=True:
    await notify_interview_complete(candidate_id)  (try/except)

═══════════════════════════════════════════════════════════════
RUNNING BOTH MODES
═══════════════════════════════════════════════════════════════

Sequential (original — unchanged):
  python hiring_workflow.py --role-id ROLE_ID --resumes r1.pdf r2.txt

Event-driven (new):
  Terminal 1: python screening_chat_server.py
  Terminal 2: python pipeline_cli.py run-demo

  Step by step:
    python pipeline_cli.py submit-batch --role-id sw-dev-dbs-hyd \
      --resumes resume1.txt resume2.txt
    python pipeline_cli.py status --role-id sw-dev-dbs-hyd
    python pipeline_cli.py interview-done --candidate-id <id>
    python pipeline_cli.py shortlist --role-id sw-dev-dbs-hyd

═══════════════════════════════════════════════════════════════
IMPLEMENTATION ORDER
═══════════════════════════════════════════════════════════════

1. candidate_store.py
2. event_bus.py
3. reactive_agents.py
4. pipeline_coordinator.py
5. pipeline_cli.py
6. Modify screening_chat_server.py (add webhook)

Verify: python -c "from reactive_agents import handle_resume_received; print('OK')"
Run:    python pipeline_cli.py run-demo
Expected: Alice SCREENED->INVITED->INTERVIEWED->SHORTLISTED, Carol REJECTED,
  final status table shows correct state counts.
```

</details>

---

## Architectural Limitations and Future Direction

The current implementation is a **production-capable proof of concept**. Before deploying at scale (e.g., DBS Bank hiring at volume), the following should be addressed:

| Limitation | Recommended Fix |
|---|---|
| `InMemorySessionService` lost on restart | Replace with Firestore or Cloud Spanner session backend |
| Non-deterministic LLM scores | Add rubric-based scoring with justification for auditability |
| No bias mitigation | Add anonymisation layer before scoring (strip name, gender pronouns, university) |
| Fixed question order | Make interviewer adaptive — probe identified resume gaps |
| No HR approval checkpoints | Add two approval gates: before invites, before final shortlist |
| No GDPR/consent tracking | Log candidate consent at resume submission time |
| No post-hire feedback loop | Capture 90-day manager ratings to calibrate scoring weights |
| Single-role pipeline | Add cross-role matching via vector similarity (Vertex AI Vector Search) |

---

## Environment Variables Reference

| Variable | Default | Required | Description |
|---|---|---|---|
| `GOOGLE_API_KEY` | — | Yes | Gemini API key from Google AI Studio |
| `SMTP_USER` | — | No | Gmail sender address |
| `SMTP_PASS` | — | No | Gmail App Password |
| `SMTP_HOST` | `smtp.gmail.com` | No | SMTP server hostname |
| `SMTP_PORT` | `587` | No | SMTP port (587 for STARTTLS) |
| `CHAT_SERVER_BASE` | `http://localhost:8080` | No | Base URL of the interview server |
| `CHAT_SERVER_PORT` | `8080` | No | Port for the interview server |
| `ADK_MODEL` | `gemini-2.0-flash-exp` | No | Gemini model ID |
| `RESUME_THRESHOLD` | `70` | No | Minimum score to receive interview invite |
| `SHORTLIST_THRESHOLD` | `80` | No | Minimum combined score for final shortlist |
| `JD_STORE_PATH` | `./jd_store.json` | No | Path to JD persistence file |
| `RESPONSE_DB_PATH` | `./interview_responses.db` | No | Path to SQLite transcript database |

---

## License

MIT

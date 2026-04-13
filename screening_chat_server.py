# =============================================================================
# screening_chat_server.py
# FastAPI server that hosts an ADK-powered conversational interviewer.
#
# Each candidate receives a unique URL:
#   http://host:8080/screen/{role_id}/{candidate_id}?name=Alice+Johnson
#
# The page opens a WebSocket connection. An ADK LlmAgent conducts a
# structured but conversational interview, asking role-specific questions
# from the question bank.  The full transcript is saved to SQLite when
# the interview completes and is later read by hiring_workflow.py (Agent 4).
#
# Run:
#   python screening_chat_server.py
#   uvicorn screening_chat_server:app --host 0.0.0.0 --port 8080
# =============================================================================

from __future__ import annotations

import json
import logging
import os
import random
import uuid
from pathlib import Path
from typing import Any, Dict, List

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools import ToolContext
from google.adk.types import Content, Part

from jd_store import jd_store
from response_store import get_transcript, init_db, list_completed, upsert_transcript

# =============================================================================
# CONFIG
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
)
logger = logging.getLogger("screening_chat_server")

MODEL            = os.getenv("ADK_MODEL", "gemini-2.0-flash-exp")
QUESTION_BANK    = json.loads(
    (Path(__file__).parent / "question_bank.json").read_text(encoding="utf-8")
)
APP_NAME         = "screening_chat"

# =============================================================================
# QUESTION SELECTION
# =============================================================================

def _build_questions(jd: Dict[str, Any]) -> List[str]:
    """
    Select 5–7 interview questions for a role.
    - Up to 3 skill-specific questions (one per must-have skill)
    - 1 nice-to-have skill question (if available)
    - 2–3 generic questions always appended
    """
    questions: List[str] = []
    used_skills: List[str] = []

    must_have  = jd.get("must_have_skills", [])
    nice_have  = jd.get("nice_to_have_skills", [])

    for skill in must_have[:3]:
        bank = QUESTION_BANK.get(skill.lower(), [])
        if bank:
            questions.append(bank[0])   # hardest first question per skill
            used_skills.append(skill)
        else:
            questions.append(
                f"Describe a significant project or challenge where you used {skill}. "
                f"What was your specific contribution and what did you learn?"
            )

    for skill in nice_have[:1]:
        bank = QUESTION_BANK.get(skill.lower(), [])
        if bank:
            questions.append(bank[0])

    # Always include 2 generic questions
    generics = QUESTION_BANK.get("generic", [])
    questions += random.sample(generics, min(2, len(generics)))

    return questions[:7]


def _format_questions_for_instruction(questions: List[str]) -> str:
    return "\n".join(f"{i+1}. {q}" for i, q in enumerate(questions))


# =============================================================================
# ADK TOOL — complete_interview
# =============================================================================

def complete_interview(transcript_summary: str, tool_context: ToolContext) -> str:
    """
    Call this tool ONLY after the candidate has answered ALL questions.
    Signals the end of the interview session and saves a summary.

    Args:
        transcript_summary: 2–3 sentence summary of the candidate's overall performance.
    """
    tool_context.state["interview_complete"] = True
    tool_context.state["transcript_summary"] = transcript_summary
    logger.info("complete_interview tool called — session marked complete")
    return (
        "Interview session marked as complete. "
        "The candidate's responses have been saved for evaluation."
    )


# =============================================================================
# ADK INTERVIEWER AGENT
# =============================================================================
# The instruction uses {key} placeholders which ADK resolves from session.state
# at runtime — this is what makes each interview fully role/candidate-specific
# without creating a new agent class per role.

INTERVIEWER_INSTRUCTION = """
You are {interviewer_name}, a senior hiring manager at {company} conducting a
structured technical interview for the {role} position.

You are interviewing: {candidate_name}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
YOUR INTERVIEW QUESTIONS (ask in this order):
{questions_formatted}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

INTERVIEW PROTOCOL — follow these rules exactly:

1. OPENING: Start with a warm, 2–3 sentence greeting. Introduce yourself by name,
   mention the role, and let the candidate know how the interview will proceed.
   Then immediately ask Question 1.

2. ONE QUESTION AT A TIME: Never ask two questions in the same message.
   After the candidate answers, acknowledge their response briefly (1 sentence),
   then transition to the next question naturally.

3. FOLLOW-UP RULE: If a response is very brief (under 25 words) or vague,
   ask ONE targeted follow-up to draw out a specific example or detail.
   Only one follow-up per question — do not probe repeatedly.

4. STAY ON SCRIPT: Do not ask questions outside the list above. Do not discuss
   compensation, benefits, or team structure — redirect politely if asked.

5. TONE: Professional, warm, and encouraging. This is a conversation, not an
   interrogation. Use the candidate's name occasionally.

6. COMPLETION: After the candidate has answered the FINAL question (question
   {total_questions}), thank them genuinely, explain next steps briefly
   ("our team will review your responses within 3–5 business days"), and call
   the complete_interview tool with a 2–3 sentence summary of how the interview
   went overall.

7. DO NOT reveal scores, make hiring decisions, or compare to other candidates.
"""

screening_interviewer_agent = LlmAgent(
    name        = "screening_interviewer",
    model       = MODEL,
    description = "ADK conversational interviewer — conducts structured role-specific interviews.",
    instruction = INTERVIEWER_INSTRUCTION,
    tools       = [complete_interview],
)

# =============================================================================
# RUNNER + SESSION SERVICE
# =============================================================================

_session_service = InMemorySessionService()

_runner = Runner(
    agent           = screening_interviewer_agent,
    app_name        = APP_NAME,
    session_service = _session_service,
)

# =============================================================================
# HTML CHAT INTERFACE
# Uses __VARIABLE__ placeholders to avoid conflicts with JS/CSS curly braces.
# =============================================================================

CHAT_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Interview — __ROLE__ at __COMPANY__</title>
<style>
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
  html, body { height: 100%; }
  body {
    font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
    background: #f0f2f5;
    display: flex; flex-direction: column; height: 100vh;
    color: #202124;
  }

  /* ── Header ── */
  .header {
    background: linear-gradient(135deg, #1a56db 0%, #1e40af 100%);
    color: #fff;
    padding: 14px 24px;
    display: flex; align-items: center; gap: 14px;
    flex-shrink: 0;
    box-shadow: 0 2px 8px rgba(0,0,0,0.15);
  }
  .header-logo {
    width: 40px; height: 40px; border-radius: 10px;
    background: rgba(255,255,255,0.2);
    display: flex; align-items: center; justify-content: center;
    font-size: 20px; font-weight: 700;
  }
  .header-text h1 { font-size: 16px; font-weight: 600; }
  .header-text p  { font-size: 12px; opacity: 0.8; margin-top: 2px; }
  .status-dot {
    width: 8px; height: 8px; border-radius: 50%;
    background: #4ade80; margin-left: auto;
    box-shadow: 0 0 0 2px rgba(74,222,128,0.3);
    animation: pulse 2s ease-in-out infinite;
  }
  @keyframes pulse { 0%,100% { opacity:1; } 50% { opacity:0.5; } }

  /* ── Banner (shown on completion) ── */
  .completed-banner {
    background: #16a34a; color: #fff;
    text-align: center; padding: 10px;
    font-size: 14px; display: none; flex-shrink: 0;
  }

  /* ── Chat area ── */
  .chat-area {
    flex: 1; overflow-y: auto; padding: 20px 16px;
    display: flex; flex-direction: column; gap: 14px;
    scroll-behavior: smooth;
  }

  /* ── Message bubbles ── */
  .msg { display: flex; gap: 10px; max-width: 78%; animation: fadeIn .2s ease; }
  @keyframes fadeIn { from { opacity:0; transform:translateY(6px); } to { opacity:1; } }

  .msg.agent     { align-self: flex-start; }
  .msg.candidate { align-self: flex-end;   flex-direction: row-reverse; }

  .avatar {
    width: 34px; height: 34px; border-radius: 50%;
    display: flex; align-items: center; justify-content: center;
    font-weight: 700; font-size: 13px; flex-shrink: 0; margin-top: 2px;
  }
  .agent     .avatar { background: #1a56db; color: #fff; }
  .candidate .avatar { background: #0ea5e9; color: #fff; }

  .bubble {
    padding: 10px 14px; border-radius: 18px;
    line-height: 1.55; font-size: 14px; word-break: break-word;
    white-space: pre-wrap;
  }
  .agent     .bubble {
    background: #fff; color: #202124;
    border-top-left-radius: 4px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.08);
  }
  .candidate .bubble {
    background: #1a56db; color: #fff;
    border-top-right-radius: 4px;
  }

  /* ── Typing indicator ── */
  .typing-indicator { display: none; }
  .dots { display: flex; gap: 5px; padding: 4px 2px; }
  .dots span {
    width: 8px; height: 8px; border-radius: 50%; background: #94a3b8;
    animation: bounce 1.2s ease-in-out infinite;
  }
  .dots span:nth-child(2) { animation-delay: .2s; }
  .dots span:nth-child(3) { animation-delay: .4s; }
  @keyframes bounce { 0%,60%,100% { transform:translateY(0); } 30% { transform:translateY(-6px); } }

  /* ── Input area ── */
  .input-area {
    background: #fff; border-top: 1px solid #e5e7eb;
    padding: 12px 16px; display: flex; gap: 10px; align-items: flex-end;
    flex-shrink: 0;
  }
  .input-area textarea {
    flex: 1; border: 1.5px solid #e5e7eb; border-radius: 22px;
    padding: 10px 16px; font-size: 14px; resize: none;
    outline: none; max-height: 130px; min-height: 42px;
    font-family: inherit; line-height: 1.5; overflow-y: auto;
    transition: border-color .2s;
  }
  .input-area textarea:focus { border-color: #1a56db; }
  .input-area textarea:disabled { background: #f9fafb; color: #9ca3af; }

  .send-btn {
    width: 42px; height: 42px; border-radius: 50%;
    background: #1a56db; color: #fff;
    border: none; cursor: pointer;
    display: flex; align-items: center; justify-content: center;
    transition: background .2s, transform .1s; flex-shrink: 0;
  }
  .send-btn:hover:not(:disabled) { background: #1e40af; transform: scale(1.05); }
  .send-btn:disabled { background: #d1d5db; cursor: not-allowed; }
  .send-btn svg { width: 18px; height: 18px; fill: #fff; }

  .char-count { font-size: 11px; color: #9ca3af; text-align: right;
                padding: 2px 6px 0; }
</style>
</head>
<body>

<div class="header">
  <div class="header-logo">__COMPANY_INITIAL__</div>
  <div class="header-text">
    <h1>Technical Interview — __ROLE__</h1>
    <p>__COMPANY__ &nbsp;·&nbsp; Candidate: __CANDIDATE_NAME__</p>
  </div>
  <div class="status-dot" id="statusDot" title="Connected"></div>
</div>

<div class="completed-banner" id="completedBanner">
  ✓ Interview complete. Thank you, __CANDIDATE_NAME__!
  Our team will review your responses and be in touch within 3–5 business days.
</div>

<div class="chat-area" id="chatArea">
  <!-- Typing indicator (hidden by default) -->
  <div class="msg agent typing-indicator" id="typingEl">
    <div class="avatar">AI</div>
    <div class="bubble">
      <div class="dots">
        <span></span><span></span><span></span>
      </div>
    </div>
  </div>
</div>

<div class="input-area" id="inputArea">
  <textarea id="msgInput" placeholder="Type your response here…" rows="1"
            maxlength="3000" disabled></textarea>
  <button class="send-btn" id="sendBtn" onclick="sendMessage()" disabled title="Send">
    <svg viewBox="0 0 24 24"><path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z"/></svg>
  </button>
</div>
<div class="char-count" id="charCount"></div>

<script>
  const ROLE_ID        = "__ROLE_ID__";
  const CANDIDATE_ID   = "__CANDIDATE_ID__";
  const CANDIDATE_NAME = "__CANDIDATE_NAME__";
  const WS_HOST        = "__WS_HOST__";
  const WS_URL         = `ws://${WS_HOST}/ws/${ROLE_ID}/${CANDIDATE_ID}?name=${encodeURIComponent(CANDIDATE_NAME)}`;

  let ws;
  let streamingBubble    = null;
  let streamingText      = "";
  let interviewComplete  = false;

  // ── WebSocket ──────────────────────────────────────────────────────────────

  function connect() {
    ws = new WebSocket(WS_URL);

    ws.onopen = () => {
      setStatus("connected");
      showTyping(true);   // agent will send opening message immediately
    };

    ws.onmessage = (evt) => {
      const msg = JSON.parse(evt.data);

      if (msg.type === "agent_chunk") {
        showTyping(false);
        if (!streamingBubble) {
          streamingBubble = appendBubble("agent", "");
        }
        streamingText += msg.text;
        streamingBubble.querySelector(".bubble").textContent = streamingText;
        scrollBottom();

      } else if (msg.type === "agent_done") {
        streamingBubble = null;
        streamingText   = "";
        if (!interviewComplete) enableInput(true);

      } else if (msg.type === "complete") {
        interviewComplete = true;
        document.getElementById("completedBanner").style.display = "block";
        document.getElementById("inputArea").style.display        = "none";
        document.getElementById("charCount").style.display        = "none";
        document.getElementById("statusDot").style.background     = "#94a3b8";
        document.getElementById("statusDot").title                = "Interview complete";

      } else if (msg.type === "error") {
        showTyping(false);
        appendBubble("agent", "⚠ " + msg.text);
        enableInput(true);
      }
    };

    ws.onclose = () => {
      setStatus("disconnected");
      if (!interviewComplete) {
        appendBubble("agent",
          "Connection lost. Please refresh the page to continue your interview.");
      }
    };

    ws.onerror = () => {
      appendBubble("agent", "Unable to connect. Please check your internet connection and refresh.");
    };
  }

  // ── UI helpers ─────────────────────────────────────────────────────────────

  function appendBubble(sender, text) {
    const area    = document.getElementById("chatArea");
    const typing  = document.getElementById("typingEl");
    const initials = sender === "agent" ? "AI" : (CANDIDATE_NAME[0] || "U").toUpperCase();

    const div     = document.createElement("div");
    div.className = `msg ${sender}`;
    div.innerHTML = `<div class="avatar">${initials}</div><div class="bubble">${text}</div>`;
    area.insertBefore(div, typing);
    scrollBottom();
    return div;
  }

  function showTyping(show) {
    document.getElementById("typingEl").style.display = show ? "flex" : "none";
    if (show) scrollBottom();
  }

  function enableInput(on) {
    const ta  = document.getElementById("msgInput");
    const btn = document.getElementById("sendBtn");
    ta.disabled  = !on;
    btn.disabled = !on;
    if (on) ta.focus();
  }

  function setStatus(state) {
    const dot = document.getElementById("statusDot");
    if (state === "connected")    { dot.style.background = "#4ade80"; dot.title = "Connected"; }
    if (state === "disconnected") { dot.style.background = "#f87171"; dot.title = "Disconnected"; }
  }

  function scrollBottom() {
    const area = document.getElementById("chatArea");
    area.scrollTop = area.scrollHeight;
  }

  // ── Send message ───────────────────────────────────────────────────────────

  function sendMessage() {
    const ta   = document.getElementById("msgInput");
    const text = ta.value.trim();
    if (!text || !ws || ws.readyState !== WebSocket.OPEN) return;

    appendBubble("candidate", text);
    ws.send(JSON.stringify({ type: "message", text }));

    ta.value = "";
    ta.style.height = "auto";
    document.getElementById("charCount").textContent = "";
    enableInput(false);
    showTyping(true);
  }

  // ── Input event listeners ─────────────────────────────────────────────────

  document.getElementById("msgInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(); }
  });

  document.getElementById("msgInput").addEventListener("input", function() {
    this.style.height = "auto";
    this.style.height = Math.min(this.scrollHeight, 130) + "px";
    const rem = 3000 - this.value.length;
    document.getElementById("charCount").textContent =
      rem < 300 ? `${rem} characters remaining` : "";
  });

  // ── Start ──────────────────────────────────────────────────────────────────
  connect();
</script>
</body>
</html>"""


COMPLETED_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<title>Interview Complete</title>
<style>
  body { font-family: 'Segoe UI', sans-serif; display:flex; align-items:center;
         justify-content:center; height:100vh; background:#f0f2f5; }
  .card { background:#fff; border-radius:16px; padding:48px; text-align:center;
          max-width:420px; box-shadow:0 4px 20px rgba(0,0,0,0.08); }
  .icon { font-size:56px; margin-bottom:16px; }
  h1 { font-size:22px; color:#1a56db; margin-bottom:8px; }
  p  { color:#6b7280; font-size:14px; line-height:1.6; }
</style></head>
<body>
<div class="card">
  <div class="icon">✅</div>
  <h1>Interview Complete</h1>
  <p>Thank you, <strong>__CANDIDATE_NAME__</strong>!<br>
  Your responses for the <strong>__ROLE__</strong> position at
  <strong>__COMPANY__</strong> have been recorded.<br><br>
  Our team will be in touch within 3–5 business days.</p>
</div>
</body></html>"""


# =============================================================================
# FASTAPI APPLICATION
# =============================================================================

app = FastAPI(
    title       = "Screening Chat Server",
    description = "ADK-powered conversational interview portal for candidates.",
    version     = "1.0.0",
)


@app.on_event("startup")
async def _startup() -> None:
    init_db()
    logger.info("Screening Chat Server started — DB initialised")


# ── Serve the interview page ──────────────────────────────────────────────────

@app.get("/screen/{role_id}/{candidate_id}", response_class=HTMLResponse)
async def serve_chat_page(
    request:      Request,
    role_id:      str,
    candidate_id: str,
    name:         str = Query(default="Candidate", alias="name"),
) -> HTMLResponse:
    """
    Serve the candidate chat interface.
    URL example: /screen/sw-dev-dbs-hyd/a3f1c92b?name=Alice+Johnson
    """
    jd = jd_store.get(role_id)
    if not jd:
        raise HTTPException(status_code=404, detail=f"Role '{role_id}' not found in JD store.")

    # If already completed, show completion page
    existing = get_transcript(candidate_id)
    if existing and existing.get("status") == "completed":
        html = (COMPLETED_HTML_TEMPLATE
                .replace("__CANDIDATE_NAME__", name)
                .replace("__ROLE__",           jd.get("role", role_id))
                .replace("__COMPANY__",         jd.get("company", "")))
        return HTMLResponse(html)

    host    = request.headers.get("host", "localhost:8080")
    company = jd.get("company", "")
    role    = jd.get("role",    role_id)

    html = (CHAT_HTML_TEMPLATE
            .replace("__ROLE__",             role)
            .replace("__COMPANY__",          company)
            .replace("__COMPANY_INITIAL__",  company[0].upper() if company else "C")
            .replace("__CANDIDATE_NAME__",   name)
            .replace("__ROLE_ID__",          role_id)
            .replace("__CANDIDATE_ID__",     candidate_id)
            .replace("__WS_HOST__",          host))

    return HTMLResponse(html)


# ── WebSocket — the interview conversation ────────────────────────────────────

@app.websocket("/ws/{role_id}/{candidate_id}")
async def websocket_interview(
    ws:           WebSocket,
    role_id:      str,
    candidate_id: str,
    name:         str = Query(default="Candidate"),
) -> None:
    await ws.accept()
    logger.info("WS connected: candidate=%s role=%s", candidate_id, role_id)

    # Load the JD
    jd = jd_store.get(role_id)
    if not jd:
        await ws.send_json({"type": "error", "text": "Role not found. Please contact HR."})
        await ws.close()
        return

    # Build question list for this role
    questions     = _build_questions(jd)
    q_formatted   = _format_questions_for_instruction(questions)

    # ADK session state — these are injected into the instruction via {key}
    session_id    = f"{candidate_id}_{role_id}"
    session_state = {
        "role":                jd.get("role", role_id),
        "company":             jd.get("company", ""),
        "candidate_name":      name,
        "interviewer_name":    "Alex",        # Can be parameterised per company
        "questions_formatted": q_formatted,
        "total_questions":     str(len(questions)),
        "interview_complete":  False,
        "transcript_summary":  "",
    }

    # Create ADK session (or get existing — handles page refresh)
    existing_session = await _session_service.get_session(
        app_name=APP_NAME, user_id=candidate_id, session_id=session_id
    )
    if not existing_session:
        await _session_service.create_session(
            app_name   = APP_NAME,
            user_id    = candidate_id,
            session_id = session_id,
            state      = session_state,
        )

    # In-memory transcript for this WebSocket connection
    messages: List[Dict[str, str]] = []

    async def _stream_agent(user_text: str) -> bool:
        """
        Run one turn of the ADK agent and stream chunks to the WebSocket.
        Returns True if the interview completed during this turn.
        """
        nonlocal messages
        content = Content(parts=[Part(text=user_text)])
        agent_response = ""

        async for event in _runner.run_async(
            user_id     = candidate_id,
            session_id  = session_id,
            new_message = content,
        ):
            if hasattr(event, "content") and event.content:
                for part in event.content.parts:
                    if hasattr(part, "text") and part.text:
                        chunk = part.text
                        agent_response += chunk
                        try:
                            await ws.send_json({"type": "agent_chunk", "text": chunk})
                        except Exception:
                            break   # client disconnected mid-stream

        if agent_response:
            messages.append({"role": "agent", "text": agent_response})
            await ws.send_json({"type": "agent_done"})

        # Check if tool set interview_complete
        session = await _session_service.get_session(
            app_name=APP_NAME, user_id=candidate_id, session_id=session_id
        )
        return bool(session and session.state.get("interview_complete", False))

    # ── Opening turn (trigger the agent to greet the candidate) ───────────────
    try:
        complete = await _stream_agent("[INTERVIEW_START] Please begin the interview.")
        if complete:
            await ws.send_json({"type": "complete"})
            _save_transcript(candidate_id, role_id, name, messages, session_id)
            return
    except WebSocketDisconnect:
        _save_transcript(candidate_id, role_id, name, messages, session_id, status="in_progress")
        return

    # ── Main conversation loop ─────────────────────────────────────────────────
    while True:
        try:
            data          = await ws.receive_json()
            candidate_msg = str(data.get("text", "")).strip()

            if not candidate_msg:
                continue

            messages.append({"role": "candidate", "text": candidate_msg})

            complete = await _stream_agent(candidate_msg)

            if complete:
                # Persist to DB before signalling client
                _save_transcript(candidate_id, role_id, name, messages, session_id,
                                 status="completed")
                await ws.send_json({"type": "complete"})
                break

        except WebSocketDisconnect:
            logger.info("WS disconnected: candidate=%s — saving partial transcript", candidate_id)
            _save_transcript(candidate_id, role_id, name, messages, session_id,
                             status="in_progress")
            break
        except Exception as exc:
            logger.error("WS error for candidate=%s: %s", candidate_id, exc, exc_info=True)
            try:
                await ws.send_json({"type": "error",
                                    "text": "An error occurred. Please refresh and continue."})
            except Exception:
                pass
            _save_transcript(candidate_id, role_id, name, messages, session_id,
                             status="in_progress")
            break

    logger.info("WS session ended: candidate=%s", candidate_id)


def _save_transcript(candidate_id: str, role_id: str, name: str,
                     messages: List[Dict[str, str]], session_id: str,
                     status: str = "completed") -> None:
    """Save the transcript to SQLite, pulling summary from ADK session state."""
    summary = ""
    try:
        import asyncio
        loop = asyncio.get_event_loop()
        session = loop.run_until_complete(
            _session_service.get_session(
                app_name=APP_NAME, user_id=candidate_id, session_id=session_id
            )
        )
        if session:
            summary = session.state.get("transcript_summary", "")
    except Exception:
        pass

    try:
        upsert_transcript(
            candidate_id   = candidate_id,
            role_id        = role_id,
            candidate_name = name,
            messages       = messages,
            status         = status,
            summary        = summary,
        )
        logger.info("Transcript saved: candidate=%s status=%s msgs=%d",
                    candidate_id, status, len(messages))
    except Exception as exc:
        logger.error("Failed to save transcript for %s: %s", candidate_id, exc)


# ── REST API for hiring pipeline polling ─────────────────────────────────────

@app.get("/api/responses/{candidate_id}")
async def get_candidate_responses(candidate_id: str) -> JSONResponse:
    """
    Return the interview transcript for a candidate.
    Called by hiring_workflow.py (Agent 4 fetch_candidate_responses tool).
    """
    data = get_transcript(candidate_id)
    if not data:
        return JSONResponse({"status": "not_found", "candidate_id": candidate_id}, status_code=404)
    return JSONResponse(data)


@app.get("/api/completed/{role_id}")
async def list_completed_candidates(role_id: str) -> JSONResponse:
    """Return all candidates who have completed their interview for a given role."""
    return JSONResponse({"completed": list_completed(role_id=role_id)})


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse({"status": "ok", "jds_loaded": len(jd_store)})


# =============================================================================
# ENTRY POINT
# =============================================================================

if __name__ == "__main__":
    uvicorn.run(
        "screening_chat_server:app",
        host    = "0.0.0.0",
        port    = int(os.getenv("CHAT_SERVER_PORT", "8080")),
        reload  = False,
        workers = 1,     # keep 1 worker so InMemorySessionService is shared
    )

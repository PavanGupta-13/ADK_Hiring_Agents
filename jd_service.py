# =============================================================================
# jd_service.py
# Standalone Job Description creation service.
#
# Runs INDEPENDENTLY of the hiring pipeline — HR calls this any time
# they want to define a new role.  Output is persisted to jd_store.json
# so the hiring pipeline can load it later by role_id.
#
# Usage:
#   python jd_service.py
#   python jd_service.py --input "Senior DevOps Engineer at DBS Bank Singapore, ..."
#   python jd_service.py --list
# =============================================================================

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import uuid
from typing import Any, Dict, Optional

from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.types import Content, Part

from jd_store import jd_store

logger = logging.getLogger("jd_service")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
)

MODEL = os.getenv("ADK_MODEL", "gemini-2.0-flash-exp")

# =============================================================================
# JD CREATION AGENT  (standalone — NOT part of SequentialAgent)
# =============================================================================

job_role_creation_agent = LlmAgent(
    name        = "job_role_creation_agent",
    model       = MODEL,
    description = "Converts informal HR job descriptions into structured JSON criteria objects.",
    instruction = """
You are a Talent Acquisition Specialist. Convert the HR job description provided
into a precise, structured JSON object that will drive automated resume screening
and interview question generation.

## Output schema — respond with ONLY this JSON, no markdown fences, no prose:
{
  "role":                string,    // normalised job title, e.g. "Software Developer"
  "company":             string,    // company name exactly as stated
  "location":            string,    // city / country, or "Remote"
  "must_have_skills":    [string],  // 3–5 non-negotiable technical skills (lowercase)
  "nice_to_have_skills": [string],  // bonus / preferred skills (lowercase)
  "experience_years":    string,    // range as "3-5" or minimum as "5+"
  "seniority":           string,    // "junior" | "mid" | "senior" | "lead"
  "work_model":          string,    // "onsite" | "hybrid" | "remote"
  "role_id":             string,    // unique kebab-case id: role-company-location, e.g. "sw-dev-dbs-hyd"
  "hr_email":            string     // if mentioned, else "hr@company.com"
}

## Classification rules
- must_have_skills:    the first 3–5 explicitly named core technologies.
- nice_to_have_skills: everything else mentioned (cloud platforms, tools, methodologies).
- seniority derived from experience_years: <2 → junior, 2–5 → mid, 6–9 → senior, 10+ → lead.
- role_id: lowercase, hyphens only, max 20 chars. Make it unique and descriptive.
- If any field cannot be inferred, use "N/A".

Respond with ONLY the JSON object.
""",
    tools = [],
)

# =============================================================================
# RUNNER
# =============================================================================

_session_service = InMemorySessionService()

_jd_runner = Runner(
    agent           = job_role_creation_agent,
    app_name        = "jd_creation_service",
    session_service = _session_service,
)

# =============================================================================
# SERVICE FUNCTION
# =============================================================================

def _extract_json_from_text(text: str) -> Optional[Dict[str, Any]]:
    """Extract the first JSON object from a possibly mixed text response."""
    text = text.strip()
    # Strip markdown fences if present
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Try finding JSON block within larger text
        match = re.search(r"\{[\s\S]+\}", text)
        if match:
            try:
                return json.loads(match.group())
            except json.JSONDecodeError:
                pass
    return None


async def create_job_description(hr_input: str) -> Dict[str, Any]:
    """
    Parse an informal HR description into structured JD JSON and persist it.

    Args:
        hr_input: Free-form HR text, e.g.
                  "Software Developer at DBS Bank Hyderabad, Node.js React Oracle, 3-5 years"

    Returns:
        The structured JD dict (also saved to jd_store).

    Raises:
        ValueError: If the agent response cannot be parsed as valid JSON.
    """
    session_id = f"jd_{uuid.uuid4().hex[:10]}"

    await _session_service.create_session(
        app_name   = "jd_creation_service",
        user_id    = "hr_system",
        session_id = session_id,
        state      = {},
    )

    full_response = ""
    async for event in _jd_runner.run_async(
        user_id     = "hr_system",
        session_id  = session_id,
        new_message = Content(parts=[Part(text=hr_input)]),
    ):
        if hasattr(event, "content") and event.content:
            for part in event.content.parts:
                if hasattr(part, "text") and part.text:
                    full_response += part.text

    logger.debug("JD agent raw response:\n%s", full_response)

    jd = _extract_json_from_text(full_response)
    if not jd:
        raise ValueError(
            f"Agent did not return valid JSON.\nRaw response:\n{full_response}"
        )

    # Guarantee role_id exists and is unique-ish
    if not jd.get("role_id"):
        role_slug  = re.sub(r"[^a-z0-9]", "-", jd.get("role", "role").lower())[:10]
        co_slug    = re.sub(r"[^a-z0-9]", "-", jd.get("company", "co").lower())[:6]
        loc_slug   = re.sub(r"[^a-z0-9]", "-", jd.get("location", "loc").lower())[:4]
        jd["role_id"] = f"{role_slug}-{co_slug}-{loc_slug}"

    role_id = jd_store.save(jd)
    logger.info("JD created and saved: role_id=%s  role=%s  company=%s",
                role_id, jd.get("role"), jd.get("company"))
    return jd


# =============================================================================
# CLI ENTRY POINT
# =============================================================================

async def _cli_main(args: argparse.Namespace) -> None:
    if args.list:
        all_jds = jd_store.list_all()
        if not all_jds:
            print("No JDs in store.")
            return
        print(f"\n{'ROLE ID':<25} {'ROLE':<30} {'COMPANY':<20} {'LOCATION'}")
        print("-" * 90)
        for j in all_jds:
            print(f"{j.get('role_id',''):<25} {j.get('role',''):<30} "
                  f"{j.get('company',''):<20} {j.get('location','')}")
        return

    if args.delete:
        removed = jd_store.delete(args.delete)
        print(f"{'Deleted' if removed else 'Not found'}: {args.delete}")
        return

    hr_text = args.input or input("Enter HR job description:\n> ").strip()
    if not hr_text:
        print("No input provided.")
        return

    print("\nProcessing...\n")
    jd = await create_job_description(hr_text)
    print(json.dumps(jd, indent=2))
    print(f"\n✓ Saved as role_id: {jd['role_id']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="JD Creation Service")
    parser.add_argument("--input",  "-i", help="HR job description text")
    parser.add_argument("--list",   "-l", action="store_true", help="List all stored JDs")
    parser.add_argument("--delete", "-d", metavar="ROLE_ID",   help="Delete a JD by role_id")
    args = parser.parse_args()
    asyncio.run(_cli_main(args))

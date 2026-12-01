import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from typing_extensions import TypedDict

from langgraph.graph import StateGraph, END

from config.settings import settings
from src.core.logger import logger
from src.integrations.ollama_client import OllamaClient
from src.integrations.gmail_client import GmailClient


class OutreachDrafterState(TypedDict, total=False):
    jd_text: str
    recipient_name: Optional[str]
    recipient_title: Optional[str]
    recipient_email: Optional[str]
    company_name: Optional[str]
    target_location: Optional[str]
    pain_point: str
    matched_anchor_project: Dict[str, Any]
    cover_letter_markdown: str
    direct_message_150words: str
    email_subject: str
    gmail_draft_result: Dict[str, Any]
    status: str
    errors: List[str]


class ContextAwareOutreachAgent:
    """Module 4: Context-Aware Cover Letter & DM Drafter

    Uses LangGraph to extract core pain points from target JDs, maps them to the
    candidate's production anchor project metrics, generates a formal 3-paragraph
    Cover Letter, crafts a punchy 150-word InMail message, and saves outbound drafts
    directly into Gmail Drafts.
    """

    def __init__(self):
        self.ollama = OllamaClient()
        self.gmail = GmailClient()
        self.profile_data = self._load_profile_data()
        self.workflow = self._build_graph()

    def _load_profile_data(self):
        from src.core.profile_repository import ProfileRepository
        return ProfileRepository().legacy_profile()

    def _build_graph(self) -> StateGraph:
        builder = StateGraph(OutreachDrafterState)

        builder.add_node("extract_pain_point", self.extract_pain_point_node)
        builder.add_node("draft_cover_letter", self.draft_cover_letter_node)
        builder.add_node("draft_direct_message", self.draft_direct_message_node)
        builder.add_node("save_gmail_draft", self.save_gmail_draft_node)

        builder.set_entry_point("extract_pain_point")
        builder.add_edge("extract_pain_point", "draft_cover_letter")
        builder.add_edge("draft_cover_letter", "draft_direct_message")
        builder.add_edge("draft_direct_message", "save_gmail_draft")
        builder.add_edge("save_gmail_draft", END)

        return builder.compile()

    # -------------------------------------------------------------------------
    # NODE 1: PAIN POINT EXTRACTION & ANCHOR PROJECT MAPPING
    # -------------------------------------------------------------------------
    async def extract_pain_point_node(self,state):
        projects=self.profile_data.get("projects",[])
        jd=state.get("jd_text","");terms=set(re.findall(r"\w+",jd.lower()))
        project=max(projects,key=lambda p:len(terms & set(re.findall(r"\w+",json.dumps(p).lower())))) if projects else {}
        prompt=f"Extract the job's operational pain point and select the most relevant saved project. Return JSON with pain_point and selected_project_id. Never invent a project. Job: {jd} Saved projects: {json.dumps(projects)}"
        result=await self.ollama.generate_json(prompt=prompt) if projects else None
        if isinstance(result,dict):
            project=next((p for p in projects if p.get("id")==result.get("selected_project_id")),project)
        return {"pain_point":result.get("pain_point",jd[:500]) if isinstance(result,dict) else jd[:500],"matched_anchor_project":project,"company_name":state.get("company_name") or "Target Organization","target_location":state.get("target_location") or ""}



    # -------------------------------------------------------------------------
    # NODE 2: FORMAL 3-PARAGRAPH COVER LETTER (ATS UPLOAD)
    # -------------------------------------------------------------------------
    async def draft_cover_letter_node(self,state):
        profile=self.profile_data;company=state.get("company_name") or "your team";personal=profile.get("personal",{})
        prompt=f"Write a formal three-paragraph cover letter with greeting and sign-off for {company}. Paragraph 1: interest and job challenge. Paragraph 2: saved relevant project and evidence. Paragraph 3: next step. Use only supplied facts and never invent skills, metrics, qualifications or availability. Profile: {json.dumps(profile)} Project: {json.dumps(state.get('matched_anchor_project',{}))} Job: {state.get('jd_text','')}"
        text=await self.ollama.generate(prompt=prompt)
        if not text:
            project=state.get("matched_anchor_project",{})
            evidence=" ".join(str(project.get(k,"")) for k in ("name","description","metrics") if project.get(k))
            text=f"Dear Hiring Team at {company},\n\nI am interested in discussing the advertised opportunity. {profile.get('summary','')}\n\n{evidence or 'I would welcome the opportunity to explain how my saved experience relates to the role.'}\n\nI would appreciate a conversation about the requirements and next steps.\n\n{personal.get('full_name','')}"
        return {"cover_letter_markdown":text}



    # -------------------------------------------------------------------------
    # NODE 3: PUNCHY 150-WORD DIRECT MESSAGE (LINKEDIN / CUTSHORT)
    # -------------------------------------------------------------------------
    async def draft_direct_message_node(self,state):
        profile=self.profile_data;recipient=state.get("recipient_name") or "Hiring Team";company=state.get("company_name") or "your team"
        prompt=f"Write a concise direct message of at most 150 words to {recipient} at {company}. Connect the saved project to the job. Use only these candidate facts; never invent experience, metrics, offers or availability. Candidate: {json.dumps(profile)} Project: {json.dumps(state.get('matched_anchor_project',{}))} Job: {state.get('jd_text','')}"
        text=await self.ollama.generate(prompt=prompt)
        if not text:
            text=f"Hi {recipient},\n\n{profile.get('summary','')}\n\nCould we discuss the role at {company}?\n{profile.get('personal',{}).get('full_name','')}"
        return {"direct_message_150words":" ".join(text.strip().split()[:150]),"email_subject":"Application introduction: "+company}



    # -------------------------------------------------------------------------
    # NODE 4: GMAIL DRAFT INTEGRATION
    # -------------------------------------------------------------------------
    async def save_gmail_draft_node(self, state: OutreachDrafterState) -> Dict[str, Any]:
        logger.info("LangGraph Outreach Node [4/4]: Saving personalized outreach email to Gmail Drafts...")
        recipient_email = state.get("recipient_email")
        if not recipient_email:
            return {"gmail_draft_result":{"status":"needs_recipient"},"status":"outreach_completed"}
        subject = state.get("email_subject") or "Application introduction: " + state.get("company_name", "")
        cover_letter = state.get("cover_letter_markdown", "")
        dm = state.get("direct_message_150words", "")

        # Use the 3-paragraph cover letter formatted as the email body, with DM as alternative
        email_body = f"""{dm}

---
ATTACHED FORMAL STATEMENT OF INTENT:

{cover_letter}
"""

        draft_result = self.gmail.create_draft(
            to_email=recipient_email,
            subject=subject,
            body_text=email_body,
        )

        return {
            "gmail_draft_result": draft_result,
            "status": "outreach_completed",
        }

    # -------------------------------------------------------------------------
    # PUBLIC RUNNER
    # -------------------------------------------------------------------------
    async def generate_outreach(
        self,
        jd_text: str,
        company_name: Optional[str] = None,
        recipient_name: Optional[str] = None,
        recipient_title: Optional[str] = None,
        recipient_email: Optional[str] = None,
        target_location: Optional[str] = None,
    ) -> OutreachDrafterState:
        """Execute the LangGraph outreach pipeline."""
        initial_state: OutreachDrafterState = {
            "jd_text": jd_text,
            "company_name": company_name,
            "recipient_name": recipient_name,
            "recipient_title": recipient_title,
            "recipient_email": recipient_email,
            "target_location": target_location,
            "errors": [],
        }
        return await self.workflow.ainvoke(initial_state)

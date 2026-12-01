import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from typing_extensions import TypedDict

import markdown
from langgraph.graph import StateGraph, END

from config.settings import settings
from src.core.logger import logger
from src.integrations.ollama_client import OllamaClient


class ResumeTailorState(TypedDict, total=False):
    jd_text: str
    company_name: Optional[str]
    target_location: Optional[str]
    extracted_requirements: Dict[str, Any]
    target_focus_area: str
    ranked_projects: List[Dict[str, Any]]
    tailored_summary: str
    tailored_markdown: str
    rendered_html: str
    pdf_path: Optional[str]
    status: str
    errors: List[str]


class DynamicResumeTailorAgent:
    """Module 3: Dynamic Resume Tailoring Agent

    Uses LangGraph to analyze a target JD, dynamically rewrite the base resume
    summary, intelligently reorder anchor projects to match the JD's architectural
    focus, and compile an ATS-compliant PDF via WeasyPrint.
    """

    def __init__(self):
        self.ollama = OllamaClient()
        self.profile_data = self._load_profile_data()
        self.css_path = settings.PROJECT_ROOT / "data" / "templates" / "resume_style.css"
        self.workflow = self._build_graph()

    def _load_profile_data(self):
        from src.core.profile_repository import ProfileRepository
        return ProfileRepository().legacy_profile()

    def _build_graph(self) -> StateGraph:
        builder = StateGraph(ResumeTailorState)

        builder.add_node("analyze_jd", self.analyze_jd_node)
        builder.add_node("rank_projects", self.rank_projects_node)
        builder.add_node("rewrite_summary", self.rewrite_summary_node)
        builder.add_node("tailor_projects", self.tailor_projects_node)
        builder.add_node("generate_markdown", self.generate_markdown_node)
        builder.add_node("compile_pdf", self.compile_pdf_node)

        builder.set_entry_point("analyze_jd")
        builder.add_edge("analyze_jd", "rank_projects")
        builder.add_edge("rank_projects", "rewrite_summary")
        builder.add_edge("rewrite_summary", "tailor_projects")
        builder.add_edge("tailor_projects", "generate_markdown")
        builder.add_edge("generate_markdown", "compile_pdf")
        builder.add_edge("compile_pdf", END)

        return builder.compile()

    # -------------------------------------------------------------------------
    # NODE 1: JD ANALYSIS
    # -------------------------------------------------------------------------
    async def analyze_jd_node(self, state: ResumeTailorState) -> Dict[str, Any]:
        jd_text = state.get("jd_text", "")
        logger.info("LangGraph Node [1/6]: Analyzing Job Description technical requirements...")

        prompt = f"""Analyze this Job Description and extract the technical requirements.
Return JSON with:
- "company_name": string (or "Target Company" if not found)
- "primary_focus": string ("multi_agent" | "rag_retrieval" | "network_telemetry" | "conversational_bi")
- "required_tech": list of strings (e.g. ["LangGraph", "AutoGen", "CrewAI", "ChromaDB", "FastAPI", "Python", "BGE Large", "BM25"])
- "location": string ("Dubai, UAE" | "Pune, India" | "Remote" | "Unspecified")
- "core_pain_point": string (e.g. "manual review latency", "high support incident volume", "slow data reporting")

Job Description:
{jd_text[:3500]}
"""
        extracted = await self.ollama.generate_json(prompt=prompt)

        # Fallback heuristic parser if Ollama is unreachable
        if not extracted or not extracted.get("required_tech"):
            extracted = self._heuristic_jd_analysis(jd_text)

        focus = extracted.get("primary_focus", "multi_agent")
        detected_company = state.get("company_name") or extracted.get("company_name", "Target Organization")
        detected_location = state.get("target_location") or extracted.get("location", "Pune / Dubai")

        logger.info(
            f"Extracted JD Profile -> Company: {detected_company} | Focus: {focus} | "
            f"Key Tech: {extracted.get('required_tech', [])[:5]}"
        )

        return {
            "company_name": detected_company,
            "target_location": detected_location,
            "extracted_requirements": extracted,
            "target_focus_area": focus,
        }

    def _heuristic_jd_analysis(self, jd_text: str) -> Dict[str, Any]:
        """Deterministic keyword parser as fallback."""
        text = jd_text.lower()
        required_tech = []

        keywords = [
            "langgraph", "autogen", "crewai", "chromadb", "bge large", "bm25",
            "fastapi", "rag", "ollama", "llama 3", "weasyprint", "playwright",
            "redis", "docker", "python", "sql", "hybrid search", "mcp"
        ]
        for kw in keywords:
            if kw in text:
                required_tech.append(kw.title())

        focus = "multi_agent"
        if "rag" in text or "vector" in text or "retrieval" in text or "legal" in text or "compliance" in text:
            focus = "rag_retrieval"
        elif "network" in text or "telemetry" in text or "syslog" in text or "incident" in text:
            focus = "network_telemetry"
        elif "sql" in text or "analytics" in text or "bi" in text or "tabular" in text:
            focus = "conversational_bi"
        elif "agent" in text or "autogen" in text or "langgraph" in text or "crewai" in text:
            focus = "multi_agent"

        location = "Pune, India" if "pune" in text or "india" in text else ("Dubai, UAE" if "dubai" in text or "uae" in text else "Pune / Dubai")

        return {
            "company_name": "Target Organization",
            "primary_focus": focus,
            "required_tech": required_tech or ["LangGraph", "FastAPI", "ChromaDB", "Python"],
            "location": location,
            "core_pain_point": "manual operational bottleneck and agent orchestration scalability",
        }

    # -------------------------------------------------------------------------
    # NODE 2: SCORE & RANK ANCHOR PROJECTS
    # -------------------------------------------------------------------------
    async def rank_projects_node(self, state):
        terms=set(re.findall(r"\w+",state.get("jd_text","").lower()))
        projects=self.profile_data.get("projects",[])
        ranked=sorted(projects,key=lambda p:len(terms & set(re.findall(r"\w+",json.dumps(p).lower()))),reverse=True)
        return {"ranked_projects":ranked}


    # -------------------------------------------------------------------------
    # NODE 3: DYNAMIC EXECUTIVE SUMMARY REWRITING
    # -------------------------------------------------------------------------
    async def rewrite_summary_node(self, state):
        # Use only facts explicitly supplied by this user.
        profile=self.profile_data
        prompt=f"Rewrite the saved summary for this JD. Never add experience, qualifications, metrics, availability or skills absent from the saved profile. Profile: {json.dumps(profile)} JD: {state.get('jd_text','')}"
        text=await self.ollama.generate(prompt=prompt)
        return {"tailored_summary":text.strip() if text else profile.get("summary","")}


    # -------------------------------------------------------------------------
    # NODE 4: TAILOR PROJECT BULLET POINTS
    # -------------------------------------------------------------------------
    async def tailor_projects_node(self, state):
        return {"ranked_projects":state.get("ranked_projects",[])}


    # -------------------------------------------------------------------------
    # NODE 5: GENERATE ATS-COMPLIANT MARKDOWN
    # -------------------------------------------------------------------------
    async def generate_markdown_node(self, state):
        from html import escape
        p=self.profile_data
        personal=p.get("personal",{})
        safe=lambda value:escape(str(value))
        lines=["# "+safe(personal.get("full_name","")),safe(personal.get("title","")),safe(personal.get("email",""))+" | "+safe(personal.get("phone","")),safe(personal.get("current_location",""))]
        lines += [safe(v) for v in p.get("urls",{}).values() if v]
        lines += ["## Summary",safe(state.get("tailored_summary",p.get("summary",""))),"## Skills",", ".join(safe(x) for x in p.get("skills",[])),"## Projects"]
        for project in state.get("ranked_projects",[]):
            lines += ["### "+safe(project.get("name","")),safe(project.get("description","")),safe(project.get("metrics","")),", ".join(safe(x) for x in project.get("stack",[]))]
            if project.get("role"):lines.append("Role: "+safe(project["role"]))
            lines.extend("- "+safe(item) for item in project.get("key_highlights",[]))
        for section in ("experience","education"):
            lines += ["## "+section.title()]
            lines += [safe(k.replace("_"," "))+": "+safe(v) for k,v in p.get(section,{}).items() if v is not None]
        text="\n\n".join(lines)
        return {"tailored_markdown":text}


    # -------------------------------------------------------------------------
    # NODE 6: COMPILE ATS-COMPLIANT PDF (WEASYPRINT)
    # -------------------------------------------------------------------------
    async def compile_pdf_node(self, state: ResumeTailorState) -> Dict[str, Any]:
        logger.info("LangGraph Node [6/6]: Converting Markdown to ATS-compliant PDF via WeasyPrint...")
        md_text = state.get("tailored_markdown", "")
        company_slug = re.sub(r"[^a-zA-Z0-9]", "_", state.get("company_name", "custom")).lower()
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        # 1. Render Markdown to HTML
        html_body = markdown.markdown(md_text, extensions=["extra", "tables"])

        # 2. Inject CSS
        css_content = ""
        if self.css_path.exists():
            with open(self.css_path, "r", encoding="utf-8") as f:
                css_content = f.read()

        full_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Resume - {state.get('company_name', 'GenAI Engineer')}</title>
<style>
{css_content}
</style>
</head>
<body>
{html_body}
</body>
</html>
"""

        # Save HTML
        html_file = settings.GENERATED_RESUMES_DIR / f"resume_{company_slug}_{timestamp}.html"
        with open(html_file, "w", encoding="utf-8") as f:
            f.write(full_html)

        pdf_file = settings.GENERATED_RESUMES_DIR / f"resume_{company_slug}_{timestamp}.pdf"

        # 3. Compile to PDF with WeasyPrint, falling back to Headless Playwright
        try:
            from weasyprint import HTML
            HTML(string=full_html).write_pdf(str(pdf_file))
            logger.info(f"Successfully generated ATS-compliant PDF via WeasyPrint: {pdf_file}")
            return {
                "rendered_html": full_html,
                "pdf_path": str(pdf_file),
                "status": "pdf_compiled_weasyprint",
            }
        except Exception as weasy_err:
            logger.warning(
                f"WeasyPrint unavailable ({weasy_err}). Engaging Playwright Chromium PDF engine..."
            )
            try:
                from playwright.async_api import async_playwright
                async with async_playwright() as p:
                    browser = await p.chromium.launch(headless=True)
                    page = await browser.new_page()
                    await page.set_content(full_html, wait_until="load")
                    await page.pdf(
                        path=str(pdf_file),
                        format="A4",
                        print_background=True,
                        margin={"top": "14mm", "bottom": "14mm", "left": "16mm", "right": "16mm"}
                    )
                    await browser.close()
                logger.info(f"Successfully generated ATS-compliant PDF via Playwright Chromium: {pdf_file}")
                return {
                    "rendered_html": full_html,
                    "pdf_path": str(pdf_file),
                    "status": "pdf_compiled_playwright",
                }
            except Exception as pw_err:
                logger.warning(
                    f"Playwright PDF generation also deferred ({pw_err}). HTML & Markdown ready at: {html_file}"
                )
                return {
                    "rendered_html": full_html,
                    "pdf_path": str(html_file),
                    "status": "html_compiled_fallback",
                }

    # -------------------------------------------------------------------------
    # PUBLIC RUNNER
    # -------------------------------------------------------------------------
    async def tailor_resume(
        self,
        jd_text: str,
        company_name: Optional[str] = None,
        target_location: Optional[str] = None,
    ) -> ResumeTailorState:
        """Run the full LangGraph pipeline to generate a tailored resume."""
        initial_state: ResumeTailorState = {
            "jd_text": jd_text,
            "company_name": company_name,
            "target_location": target_location,
            "errors": [],
        }
        result = await self.workflow.ainvoke(initial_state)
        return result

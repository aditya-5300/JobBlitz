import json
import re
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field

from config.settings import settings
from src.core.logger import logger
from src.core.llm_router import LLMRouter
from src.agents.simulator.prompts import (
    HR_PUNE_GCC_SYSTEM_PROMPT,
    HR_DUBAI_AGENCY_SYSTEM_PROMPT,
    COACH_EVALUATOR_SYSTEM_PROMPT,
)


class NegotiationTurnResult(BaseModel):
    turn_index: int
    recruiter_message: str
    candidate_message: Optional[str] = None
    anchoring_score: int = 0
    confidentiality_maintained: bool = True
    value_framing_score: int = 0
    overall_score: int = 0
    strengths: List[str] = Field(default_factory=list)
    vulnerabilities: List[str] = Field(default_factory=list)
    recommended_counter_script: str = ""


class NegotiationSimulatorEngine:
    """Module 6: Counter-Offer & Interview Simulator Engine

    Simulates high-stakes compensation negotiations between an ambitious GenAI engineer
    and seasoned HR recruiters in Pune GCCs and Dubai AI agencies.
    """

    def __init__(self, scenario: str = "pune_gcc", temperature: float = 0.3):
        self.scenario = scenario.lower()
        self.router = LLMRouter(temperature=temperature)
        self.conversation_history: List[Dict[str, str]] = []
        self.turn_count = 0
        self.profile_data = self._load_profile_data()

    def _load_profile_data(self):
        from src.core.profile_repository import ProfileRepository
        return ProfileRepository().legacy_profile()

    def get_system_prompt(self):
        return "Simulate a recruiter. Use only saved candidate facts and facts stated in this conversation. Do not infer offers, citizenship, salary, availability or experience. Saved profile: " + json.dumps(self.profile_data)


    def get_initial_opener(self):
        personal=self.profile_data.get("personal",{});comp=self.profile_data.get("compensation",{})
        key="dubai_expected_aed_monthly" if "dubai" in self.scenario else "expected_ctc_min_lpa"
        target=comp.get(key)
        target_text=f"your target of {target} {'AED per month' if 'dubai' in self.scenario else 'LPA'}" if target is not None else "your compensation expectations"
        return f"Let's discuss {target_text}. Which of your achievements supports that expectation, and how flexible is the proposed structure?"



    async def evaluate_candidate_response(self,candidate_response,last_recruiter_challenge):
        text=candidate_response.casefold();comp=self.profile_data.get("compensation",{})
        target=comp.get("dubai_expected_aed_monthly" if "dubai" in self.scenario else "expected_ctc_min_lpa")
        numbers=[float(x.replace(",","")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?",text)]
        anchored=target is not None and float(target) in numbers
        metrics=bool(re.search(r"\d+(?:\.\d+)?\s*%",text))
        confidentiality=not bool(re.search(r"(?:offer (?:is )?from|company is|offer letter from)\s+\w+",text))
        skills=self.profile_data.get("skills",[]);has_tech=any(str(skill).casefold() in text for skill in skills)
        baseline={"anchoring_score":85 if anchored else 50,"confidentiality_maintained":confidentiality,"value_framing_score":85 if metrics and has_tech else (70 if metrics else 55),"overall_score":max(20,min(100,75-(0 if anchored else 25)-(0 if confidentiality else 30)+(15 if metrics else 0))),"strengths":[],"vulnerabilities":[],"recommended_counter_script":"Explain your expectations using your own saved experience and achievements."}
        if anchored:baseline["strengths"].append("Supported the saved compensation target.")
        else:baseline["vulnerabilities"].append("State your target compensation explicitly.")
        if metrics:baseline["strengths"].append("Used measurable evidence.")
        else:baseline["vulnerabilities"].append("Support the request with your actual results.")
        if not confidentiality:baseline["vulnerabilities"].append("Avoid disclosing confidential competing-offer details.")
        prompt=f"Evaluate the candidate response. Return JSON with anchoring_score (0-100), confidentiality_maintained (boolean), value_framing_score (0-100), overall_score (0-100), strengths (list), vulnerabilities (list) and recommended_counter_script. Use only saved facts. Challenge: {last_recruiter_challenge} Response: {candidate_response}"
        result=await self.router.generate_json(prompt=prompt,system_prompt=self.get_system_prompt())
        if isinstance(result,dict):
            for key in ("anchoring_score","value_framing_score","overall_score"):
                if isinstance(result.get(key),(int,float)) and not isinstance(result[key],bool):baseline[key]=max(0,min(100,int(result[key])))
            for key in ("strengths","vulnerabilities"):
                if isinstance(result.get(key),list):baseline[key]=[str(v) for v in result[key]]
            if isinstance(result.get("confidentiality_maintained"),bool):baseline["confidentiality_maintained"]=confidentiality and result["confidentiality_maintained"]
            if isinstance(result.get("recommended_counter_script"),str) and result["recommended_counter_script"].strip():baseline["recommended_counter_script"]=result["recommended_counter_script"]
        return baseline



    async def generate_recruiter_counter(self,candidate_response):
        self.conversation_history.append({"role":"candidate","content":candidate_response})
        history="\n".join(f"{item['role']}: {item['content']}" for item in self.conversation_history[-6:])
        prompt=f"Continue the salary negotiation in character as a recruiter. Challenge the candidate constructively, using the saved target rather than invented offers. Keep the reply to 2-4 sentences. Conversation:\n{history}"
        text=await self.router.generate(prompt=prompt,system_prompt=self.get_system_prompt())
        text=text or "Which of your achievements best supports that expectation, and which aspects of the compensation structure could we discuss?"
        self.conversation_history.append({"role":"recruiter","content":text.strip()})
        self.turn_count+=1
        return text.strip()



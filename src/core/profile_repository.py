"""Profile and screening answers belong exclusively to the authenticated user."""
import copy,json,os,re,tempfile
from pathlib import Path
from typing import Any,Dict,List,Optional
from src.core.json_store import get_path_lock, read_json, write_json_atomic
from src.core.user_context import UserPath,user_id
from config.settings import settings

class ProfileRepository:
    FILE_PATH = UserPath("DATA_DIR", "candidate_profile.json")
    DEFAULT_PROFILE = {"personal":{},"credentials":{},"urls":{},"compensation":{},"education":{},"experience":{},"skills":[],"projects":[],"summary":"","qa_bank":{},"excluded_companies":[],"preferences":{},"active_resume_filename":""}
    def __init__(self):
        with get_path_lock(self.FILE_PATH):
            if not self.FILE_PATH.exists():
                from src.core.accounts import db
                with db() as c: row=c.execute("SELECT name,email FROM users WHERE id=?",(user_id(),)).fetchone()
                data=copy.deepcopy(self.DEFAULT_PROFILE)
                if row: data["personal"]={"full_name":row["name"],"email":row["email"]}
                self.save(data)
    def load(self):
        data=read_json(self.FILE_PATH, default=copy.deepcopy(self.DEFAULT_PROFILE))
        if not isinstance(data, dict):
            data=copy.deepcopy(self.DEFAULT_PROFILE)
        personal=data.setdefault("personal",{})
        if not personal.get("notice_period") and personal.get("notice_period_days") is not None:personal["notice_period"]=str(personal["notice_period_days"])+" days"
        return data
    def save(self,data):
        if not isinstance(data,dict): raise ValueError("Profile must be an object")
        merged=copy.deepcopy(self.DEFAULT_PROFILE); merged.update(data)
        for key in ("personal","credentials","urls","compensation","education","experience","qa_bank","preferences"):
            if not isinstance(merged[key],dict): raise ValueError(key+" must be an object")
        for key in ("skills","projects","excluded_companies"):
            if not isinstance(merged[key],list): raise ValueError(key+" must be an array")
        for value in merged["urls"].values():
            if value and (not isinstance(value,str) or not value.startswith(("https://","http://"))): raise ValueError("Profile URLs must use HTTP or HTTPS")
        active=merged.get("active_resume_filename","")
        if active and (Path(active).name!=active or "/" in active or "\\" in active): raise ValueError("Invalid resume filename")
        write_json_atomic(self.FILE_PATH, merged, indent=2)
    @staticmethod
    def get_persistent_resume_path():
        profile=ProfileRepository().load()
        suffix=Path(profile.get("resume_file",{}).get("filename","")).suffix.lower()
        if suffix not in {".pdf",".docx",".doc"}:suffix=".pdf"
        path=settings.DATA_DIR / "resumes" / ("candidate_resume"+suffix)
        return path if path.is_file() else None

    def get_resume_path(self):
        path=self.get_persistent_resume_path()
        if path: return path
        active=self.load().get("active_resume_filename","")
        if active:
            path=(settings.GENERATED_RESUMES_DIR / active).resolve()
            if path.is_relative_to(settings.GENERATED_RESUMES_DIR.resolve()) and path.is_file(): return path
        candidates=list(settings.GENERATED_RESUMES_DIR.glob("*.pdf"))
        if candidates:return max(candidates,key=lambda p:p.stat().st_mtime)
        raise FileNotFoundError("Upload your resume first")
    def get_excluded_companies(self): return self.load().get("excluded_companies",[])
    @staticmethod
    def is_company_excluded(company_name,excluded_companies):
        clean=lambda s: re.sub(r"[^a-z0-9 ]","",str(s).lower()).strip()
        name=clean(company_name)
        return bool(name) and any(clean(e) and clean(e) in name for e in excluded_companies)
    def get_answer_details(self,question,choices=None,is_dubai=False):
        profile=self.load(); q=question.casefold().strip(); personal=profile["personal"]; comp=profile["compensation"]
        value=None; reason="unknown_question_requires_input"; numeric=None; unit=None
        tokens=set(re.findall(r"\w+",q))
        # Exact and phrase/token matching preserve saved screening patterns.
        for key,answer in profile["qa_bank"].items():
            phrase=key.replace("_"," ").casefold().strip()
            words=set(re.findall(r"\w+",phrase))
            if phrase==q or (phrase and phrase in q) or (len(words)>=2 and words.issubset(tokens)):
                value=answer;reason="qa_bank:"+key;break
        if value is None:
            if "serving notice" in q or "notice period served" in q:
                if personal.get("serving_notice_period") is not None: value="Yes" if personal["serving_notice_period"] else "No"
            elif "notice" in q or "days required" in q:
                numeric=personal.get("notice_period_days");unit="days"
                value=f"{numeric} days" if numeric is not None else personal.get("notice_period")
            elif "expect" in q and any(w in q for w in ("ctc","salary","compensation","package","fixed")):
                numeric=comp.get("dubai_expected_aed_monthly" if is_dubai or "aed" in q else "expected_ctc_min_lpa");unit="AED" if is_dubai or "aed" in q else "LPA"
                value=f"{numeric} {unit}" if numeric is not None else None
            elif any(w in q for w in ("current ctc","current salary","current compensation")):
                numeric=comp.get("current_ctc_lpa");value=f"{numeric} LPA" if numeric is not None else None
            elif any(w in q for w in ("relevant experience","python experience","genai experience")):
                numeric=personal.get("relevant_experience_years");value=numeric
            elif any(w in q for w in ("total experience","overall experience","years of experience")):
                numeric=personal.get("years_of_experience");value=numeric
            elif any(term in q for term in ("tell us about yourself","professional summary","introduce yourself")):
                value=profile.get("summary")
            elif any(p in q for p in ("living in or ready to relocate to","willing to relocate to","ready to relocate to")):
                m_city=re.search(r"relocate\s+to\s+([a-z\s]+)",q)
                if m_city:
                    asked_city=re.sub(r"\s+"," ",m_city.group(1).strip(" ?.,")).casefold()
                    raw_locs=[personal.get("current_location")]+list(profile.get("preferences",{}).get("target_locations") or [])
                    allowed_cities=set()
                    for raw in raw_locs:
                        if not raw: continue
                        city_part=re.split(r"[,/(-]",str(raw))[0].strip().casefold()
                        city_part=re.sub(r"\s+"," ",city_part)
                        if city_part: allowed_cities.add(city_part)
                    if asked_city and asked_city in allowed_cities:
                        value="Yes";reason="profile:relocation_target_match"
            else:
                mapping={"linkedin":profile["urls"].get("linkedin"),"github":profile["urls"].get("github"),"portfolio":profile["urls"].get("portfolio"),"current location":personal.get("current_location"),"current city":personal.get("current_location"),"gender":personal.get("gender"),"degree":profile["education"].get("degree"),"highest qualification":profile["education"].get("degree")}
                value=next((item for key,item in mapping.items() if key in q),None)
            if value is not None:reason="profile"
        answer="" if value is None else str(value)
        if isinstance(value,bool):answer="Yes" if value else "No"
        if choices and answer:
            answer=self._find_best_numeric_choice(numeric,choices,unit) if numeric is not None else self._match_or_value(answer,choices)
        return {"answer":answer,"is_known":bool(answer),"question":question,"choices":choices or [],"reason":reason if answer else "unknown_question_requires_input"}

    def _match_or_value(self,target,choices):
        if not choices:return str(target)
        text=str(target).casefold().strip()
        exact=next((str(c) for c in choices if str(c).casefold().strip()==text),"")
        if exact:return exact
        # Do not match 'Yes' to 'Yes, requiring sponsorship' or pick a default.
        if text in {"yes","no"}:return ""
        return next((str(c) for c in choices if text and text in str(c).casefold()),"")

    def _find_best_numeric_choice(self,value,choices,unit=None):
        if value is None:return ""
        target=float(value)
        for choice in choices:
            label=str(choice).casefold();numbers=[float(x) for x in re.findall(r"\d+(?:\.\d+)?",label)]
            if unit=="days" and "month" in label:numbers=[n*30 for n in numbers]
            if unit=="days" and "immediate" in label and target==0:return str(choice)
            if len(numbers)>=2 and numbers[0]<=target<=numbers[1]:return str(choice)
            if len(numbers)==1 and (numbers[0]==target or (("+" in label or "above" in label or "more than" in label) and target>=numbers[0])):return str(choice)
        return ""

    def get_answer(self,question,choices=None,is_dubai=False): return self.get_answer_details(question,choices,is_dubai)["answer"]
    def add_qa_answer(self,question,answer):
        profile=self.load(); profile["qa_bank"][question.strip().lower()]=answer; self.save(profile)
    def legacy_profile(self):
        data=self.load()
        # Document/LLM consumers never receive portal passwords or private paths.
        data={key:copy.deepcopy(data[key]) for key in ("personal","urls","compensation","education","experience","skills","projects","summary","preferences")}
        personal=data["personal"]
        personal.setdefault("title",personal.get("headline") or data["experience"].get("current_designation", ""))
        personal.update({k:data["urls"].get(k,"") for k in ("linkedin","github","portfolio")})
        if not personal.get("notice_period") and personal.get("notice_period_days") is not None: personal["notice_period"]=str(personal["notice_period_days"])+" days"
        for key in ("phone","email","notice_period","uae_relocation_status","full_name"):personal.setdefault(key,"")
        return {**data,"personal":personal,"anchor_projects":data.get("projects",[]),"executive_summary":data.get("summary","")}


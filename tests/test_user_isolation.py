"""Run in a temporary private store; never reads or changes real user records."""
import os,tempfile,unittest,asyncio,json
from pathlib import Path
_store=tempfile.TemporaryDirectory();os.environ['JOB_HUNT_STORAGE_ROOT']=_store.name
from fastapi.testclient import TestClient
from src.api.main import app
from src.core.accounts import identify,COOKIE
from src.core.user_context import current_user,current_settings
from config.settings import load_user_settings,settings
from src.core.profile_repository import ProfileRepository
from config.service_urls import service_url
class IsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.a=TestClient(app);cls.b=TestClient(app);cls.anon=TestClient(app)
        for client,name in [(cls.a,'Alpha'),(cls.b,'Beta')]:
            result=client.post('/api/auth/register',json={'name':name,'email':name.lower()+'@example.test','password':'a-long-test-password'})
            assert result.status_code==200,result.text
    def test_01_unauthenticated_access(self):
        for path in ['/api/profile','/api/cron/status','/resumes/resume.pdf','/logs/orchestrator.log']:
            self.assertIn(self.anon.get(path,follow_redirects=False).status_code,(401,307))
    def test_02_blank_profiles(self):
        a=self.a.get('/api/profile').json();b=self.b.get('/api/profile').json()
        self.assertEqual(a['personal']['full_name'],'Alpha');self.assertEqual(b['personal']['full_name'],'Beta')
        self.assertEqual(a['skills'],[]);self.assertEqual(a['qa_bank'],{});self.assertEqual(a['credentials'],{})
    def test_03_profile_persistence(self):
        value=self.a.get('/api/profile').json();value['personal']['phone']='111-test';value['urls']={'portfolio':'https://alpha.example.test'}
        self.assertEqual(self.a.post('/api/profile',json=value).status_code,200)
        self.assertEqual(self.a.get('/api/profile').json()['urls'],value['urls'])
        self.assertNotIn('111-test',self.b.get('/api/profile').text)
        fresh=TestClient(app);self.assertEqual(fresh.post('/api/auth/login',json={'email':'alpha@example.test','password':'a-long-test-password'}).status_code,200)
        self.assertEqual(fresh.get('/api/profile').json()['personal']['phone'],'111-test')
    def test_04_credentials_isolation(self):
        self.assertEqual(self.a.post('/api/settings/apis',json={'groq_api_key':'alpha-private-key'}).status_code,200)
        self.assertEqual(self.b.get('/api/settings/apis').json()['groq_api_key'],'')
        resp_a = self.a.get('/api/settings/apis')
        self.assertEqual(resp_a.status_code, 200)
        data_a = resp_a.json()
        self.assertEqual(data_a['groq_api_key'], '••••••••')
        self.assertTrue(data_a.get('groq_api_key_configured'))
        self.assertNotIn('alpha-private-key', resp_a.text)
    def test_05_context_and_files(self):
        for client,marker in [(self.a,'alpha'),(self.b,'beta')]:
            uid=identify(client.cookies.get(COOKIE))['id'];t=current_user.set(uid);v=current_settings.set(load_user_settings(uid))
            try:
                (settings.GENERATED_RESUMES_DIR/'same.pdf').write_bytes(marker.encode())
                (settings.SESSIONS_DIR/'indeed_state.json').write_text(marker)
                from src.automation.naukri_scraper import NaukriJobScraper
                scraper=NaukriJobScraper();scraper.save_applied_ledger({marker:{'status':'test'}})
                from src.automation.pending_questions_manager import PendingQuestionsManager
                PendingQuestionsManager().save_pending({marker:{'question':'private'}})
            finally:current_settings.reset(v);current_user.reset(t)
        self.assertEqual(self.a.get('/resumes/same.pdf').content,b'alpha');self.assertEqual(self.b.get('/resumes/same.pdf').content,b'beta')
        self.assertNotIn('alpha',self.b.get('/api/applied-jobs').text)
        self.assertEqual(self.a.get('/sessions/indeed_state.json').status_code,404)
        self.assertNotEqual(self.a.get('/resumes/../settings.json').status_code,200)
    def test_06_resume_upload_isolation(self):
        result=self.a.post('/api/profile/upload-resume',files={'file':('alpha.pdf',b'%PDF-1.4 alpha','application/pdf')})
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(self.a.get('/api/profile/resume').status_code,200)
        self.assertEqual(self.b.get('/api/profile/resume').content,b'beta')  # Same-account generated-PDF fallback; never Alpha's upload.
    def test_07_urls_and_scope(self):
        self.assertEqual(self.a.post('/api/settings/worker',json={'SERVICE_URLS':{'https_www_naukri_com_nlogin_login':'https://alpha.example.test/login'}}).status_code,200)
        for client,expected in [(self.a,'https://alpha.example.test/login'),(self.b,'https://www.naukri.com/nlogin/login')]:
            uid=identify(client.cookies.get(COOKIE))['id'];t=current_user.set(uid);v=current_settings.set(load_user_settings(uid))
            try:
                from src.automation.sso_manager import SSOManager
                self.assertEqual(SSOManager('naukri').config['login_url'],expected)
                self.assertEqual(ProfileRepository().get_answer('Are you a citizen?'),'')
            finally:current_settings.reset(v);current_user.reset(t)
        self.assertEqual(self.a.post('/api/settings/worker',json={'DATA_DIR':'C:/other'}).status_code,400)
    def test_08_csrf_and_path_validation(self):
        self.assertEqual(self.a.post('/api/profile',json={},headers={'origin':'https://evil.example'}).status_code,403)
        self.assertEqual(self.a.post('/api/profile',json={'active_resume_filename':'../secret.pdf'}).status_code,400)
        self.assertEqual(self.a.post('/api/profile',json={'urls':{'portfolio':'javascript:alert(1)'}}).status_code,400)
    def test_09_scheduler_instances(self):
        from src.automation.hourly_apply_cron import hourly_cron_service,_user_crons
        for client in [self.a,self.b]:
            self.assertFalse(client.get('/api/cron/status').json()['is_running'])
        self.assertEqual(len(_user_crons),2)
        self.assertEqual(self.a.post('/api/cron/toggle').json()['status'],'needs_profile')
    def test_10_logout_revokes_session(self):
        c=TestClient(app);c.post('/api/auth/login',json={'email':'alpha@example.test','password':'a-long-test-password'});token=c.cookies.get(COOKIE)
        c.post('/api/auth/logout');self.assertIsNone(identify(token))
    def test_11_invalid_password(self):
        self.assertEqual(self.anon.post('/api/auth/login',json={'email':'alpha@example.test','password':'wrong'}).status_code,401)
    def test_12_no_context_fails_closed(self):
        with self.assertRaises(RuntimeError):_=settings.DATA_DIR
    def test_13_parallel_reads(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(4) as pool:
            results=list(pool.map(lambda c:c.get('/api/profile').json()['personal']['full_name'],[self.a,self.b]*5))
        self.assertEqual(results,['Alpha','Beta']*5)
    def test_14_background_context_and_scheduler(self):
        from src.automation.hourly_apply_cron import HourlyApplyCron
        async def verify():
            tasks=[]
            async def capture():
                await asyncio.sleep(0)
                return await asyncio.to_thread(lambda: str(settings.DATA_DIR))
            for client in (self.a,self.b):
                uid=identify(client.cookies.get(COOKIE))["id"];t=current_user.set(uid);v=current_settings.set(load_user_settings(uid))
                try: tasks.append(asyncio.create_task(capture()))
                finally: current_settings.reset(v);current_user.reset(t)
            paths=await asyncio.gather(*tasks)
            self.assertNotEqual(paths[0],paths[1])
        asyncio.run(verify())
    def test_15_settings_restart_and_questions(self):
        uid=identify(self.a.cookies.get(COOKIE))["id"];t=current_user.set(uid);v=current_settings.set(load_user_settings(uid))
        try:
            self.assertEqual(settings.GROQ_API_KEY,"alpha-private-key")
            repo=ProfileRepository();repo.add_qa_answer("Do you hold a passport?","I will answer this personally")
            self.assertTrue(repo.get_answer_details("Do you hold a passport?")["is_known"])
            self.assertEqual(repo.get_answer("Unknown question",["Yes","No"]),"")
        finally:current_settings.reset(v);current_user.reset(t)
        self.assertEqual(self.b.get('/api/profile').json()['qa_bank'],{})
    def test_16_ledger_api_and_compensation(self):
        self.assertEqual(self.b.get('/api/applied-jobs').status_code,200)
        self.assertEqual(self.a.post('/api/settings/portals',json={'india_target_min':12.5}).status_code,200)
        self.assertEqual(self.a.get('/api/profile').json()['compensation']['expected_ctc_min_lpa'],12.5)
        self.assertNotIn('expected_ctc_min_lpa',self.b.get('/api/profile').json()['compensation'])
    def test_17_blank_profile_generation(self):
        from src.agents.resume_tailor.tailor_graph import DynamicResumeTailorAgent
        from src.agents.outreach_drafter.outreach_graph import ContextAwareOutreachAgent
        uid=identify(self.b.cookies.get(COOKIE))["id"];t=current_user.set(uid);v=current_settings.set(load_user_settings(uid))
        try:
            agent=DynamicResumeTailorAgent()
            state=asyncio.run(agent.rank_projects_node({'jd_text':'user role'}));self.assertEqual(state['ranked_projects'],[])
            result=asyncio.run(agent.generate_markdown_node({'ranked_projects':[]}));self.assertIn('Beta',result['tailored_markdown']);self.assertNotIn('Alpha',result['tailored_markdown'])
            outreach=ContextAwareOutreachAgent();result=asyncio.run(outreach.extract_pain_point_node({'jd_text':'user job'}));self.assertEqual(result['matched_anchor_project'],{})
        finally:current_settings.reset(v);current_user.reset(t)
    def test_19_local_job_urls_blocked(self):
        self.assertEqual(self.a.post('/api/auto-apply/run',json={'url':'file:///private/resume.pdf'}).status_code,422)
        self.assertEqual(self.a.post('/api/naukri/auto-apply',json={'job_url':'file:///private/resume.pdf'}).status_code,422)
    def test_18_dashboard_and_settings_roundtrip(self):
        response=self.a.get('/')
        self.assertEqual(response.status_code,200)
        self.assertNotIn('{{ service_url:',response.text)
        config=self.a.get('/api/settings/worker').json()
        self.assertEqual(self.a.post('/api/settings/worker',json=config).status_code,200)
    def test_20_integration_upload_isolation(self):
        result=self.a.post('/api/settings/credentials/google_service_account',files={'file':('service.json',b'{"type":"service_account","client_email":"test@example.test"}','application/json')})
        self.assertEqual(result.status_code,200)
        for client,expected in [(self.a,True),(self.b,False)]:
            uid=identify(client.cookies.get(COOKIE))["id"]
            self.assertEqual(bool(load_user_settings(uid).GOOGLE_APPLICATION_CREDENTIALS),expected)
        self.assertEqual(self.a.get('/data/google_service_account.json').status_code,404)
if __name__=='__main__': unittest.main()

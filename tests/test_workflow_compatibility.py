"""Offline feature regression checks. Network, email and portal actions are mocked."""
import ast,asyncio,contextlib,inspect,json,re,unittest,uuid
from pathlib import Path
from unittest.mock import AsyncMock,Mock,patch
# Initializes a temporary private store before application imports.
from tests import test_user_isolation as fixture
from fastapi.testclient import TestClient
from src.api.main import app
from src.core.accounts import identify,COOKIE
from src.core.user_context import current_user,current_settings
from config.settings import load_user_settings,settings
from src.core.profile_repository import ProfileRepository

class WorkflowCompatibilityTests(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  cls.client=TestClient(app);cls.email='workflow-'+uuid.uuid4().hex+'@example.test'
  assert cls.client.post('/api/auth/register',json={'name':'Workflow User','email':cls.email,'password':'workflow-test-password'}).status_code==200
  cls.uid=identify(cls.client.cookies.get(COOKIE))['id']
  with cls.context():
   p=ProfileRepository().load();p.update({'summary':'Built a scheduling tool that reduced task latency by 25%.','skills':['Python','SQL'],'projects':[{'id':'my-project','name':'Scheduling tool','role':'Developer','description':'A scheduling tool','metrics':'25% lower latency','stack':['Python'],'key_highlights':['Built durable queues']}],'experience':{'current_company':'User employer','current_designation':'Developer'},'education':{'degree':'User degree'},'compensation':{'expected_ctc_min_lpa':12,'current_ctc_lpa':8},'qa_bank':{'valid_passport':'Yes'},'preferences':{'keywords':['Python developer'],'target_locations':['User city']}});p['personal'].update({'years_of_experience':4,'notice_period_days':30,'serving_notice_period':False});p['credentials']={'standard_password':'NEVER-SEND-THIS-SECRET'};ProfileRepository().save(p)
 @classmethod
 @contextlib.contextmanager
 def context(cls):
  a=current_user.set(cls.uid);b=current_settings.set(load_user_settings(cls.uid))
  try: yield
  finally:current_settings.reset(b);current_user.reset(a)
 def test_01_simulator_score_contract_offline(self):
  from src.agents.simulator.negotiation_engine import NegotiationSimulatorEngine
  with self.context():
   engine=NegotiationSimulatorEngine();engine.router.generate_json=AsyncMock(return_value=None)
   result=asyncio.run(engine.evaluate_candidate_response('My target is 12 LPA, based on 25% lower latency.','What salary?'))
   required={'anchoring_score','confidentiality_maintained','value_framing_score','overall_score','strengths','vulnerabilities','recommended_counter_script'}
   self.assertFalse(required-set(result),required-set(result))
 def test_02_direct_message_generation(self):
  from src.agents.outreach_drafter.outreach_graph import ContextAwareOutreachAgent
  with self.context():
   agent=ContextAwareOutreachAgent();agent.ollama.generate=AsyncMock(return_value='Hi Hiring Lead, I built a scheduling tool with 25% lower latency. Could we discuss your role?')
   result=asyncio.run(agent.draft_direct_message_node({'recipient_name':'Hiring Lead','company_name':'Target company','jd_text':'Python developer'}))
   self.assertTrue(agent.ollama.generate.await_count,'The direct message workflow must generate a message, not copy the summary')
   self.assertIn('Hiring Lead',result['direct_message_150words']);self.assertLessEqual(len(result['direct_message_150words'].split()),150)
 def test_03_screening_numeric_and_known_flags(self):
  with self.context():
   repo=ProfileRepository()
   self.assertEqual(repo.get_answer('How many years of experience?', ['0-2 years','3-5 years','6+ years']),'3-5 years')
   self.assertEqual(repo.get_answer('What is your expected salary?', ['8 LPA','12 LPA','16 LPA']),'12 LPA')
   self.assertEqual(repo.get_answer('Are you currently serving notice?', ['Yes','No']),'No')
   self.assertEqual(repo.get_answer('What is your notice period?', ['Immediate','1 month','3 months']),'1 month')
   self.assertEqual(repo.get_answer('Do you hold a valid passport?', ['Yes','No']),'Yes')
 def test_04_generated_html_preview(self):
  with self.context(): (settings.GENERATED_RESUMES_DIR/'preview.html').write_text('<html><body>Own resume preview</body></html>',encoding='utf-8')
  response=self.client.get('/resumes/preview.html')
  self.assertEqual(response.status_code,200)
  self.assertTrue(response.headers['content-type'].startswith('text/html'))
  self.assertIn('inline',response.headers.get('content-disposition',''))
  self.assertIn('sandbox',response.headers.get('content-security-policy',''))
 def test_05_document_upload_preserves_type(self):
  result=self.client.post('/api/profile/upload-resume',files={'file':('my_resume.docx',b'PK test docx','application/vnd.openxmlformats-officedocument.wordprocessingml.document')})
  self.assertEqual(result.status_code,200,result.text)
  result=self.client.get('/api/profile/resume');self.assertEqual(result.status_code,200)
  self.assertIn('.docx',result.headers.get('content-disposition',''))
  self.assertIn('wordprocessingml',result.headers.get('content-type',''))
 def test_06_documents_do_not_send_credentials(self):
  from src.agents.resume_tailor.tailor_graph import DynamicResumeTailorAgent
  with self.context():
   agent=DynamicResumeTailorAgent();agent.ollama.generate=AsyncMock(return_value='User summary')
   asyncio.run(agent.rewrite_summary_node({'jd_text':'Python developer'}))
   self.assertNotIn('NEVER-SEND-THIS-SECRET',str(agent.ollama.generate.await_args))
 def test_07_settings_field_roundtrip(self):
  result=self.client.post('/api/settings/apis',json={'ollama_url':'http://user-model.example.test:11434','ollama_model':'my-model','groq_model':'my-cloud-model'})
  self.assertEqual(result.status_code,200,result.text)
  data=self.client.get('/api/settings/apis').json()
  self.assertEqual(data['ollama_url'],'http://user-model.example.test:11434');self.assertEqual(data['ollama_model'],'my-model')
 def test_08_paused_question_add_resolve_persistence(self):
  from src.automation.pending_questions_manager import PendingQuestionsManager
  with self.context():
   manager=PendingQuestionsManager();manager.add_pending_question('job-test','Role','Company','https://jobs.example.test/role','User city','Question needing input',['Yes','No'])
   self.assertTrue(manager.load_pending())
   repo=ProfileRepository();repo.add_qa_answer('Question needing input','No')
   self.assertEqual(repo.get_answer('Question needing input',['Yes','No']),'No')
 def test_09_all_legacy_api_routes_retained(self):
  expected={tuple(item) for item in json.loads((Path(__file__).parent/'fixtures'/'legacy_api_routes.json').read_text(encoding='utf-8'))}
  actual={(method,route.path) for route in app.routes for method in getattr(route,'methods',[])}
  self.assertFalse(expected-actual,expected-actual)
 def test_10_multiportal_routing_and_modes(self):
  from src.automation.naukri_scraper import NaukriJobScraper
  from src.automation.indeed_scraper import IndeedJobScraper
  from src.automation.cutshort_scraper import CutshortJobScraper
  from src.automation.wellfound_scraper import WellfoundJobScraper
  from src.automation.hirist_scraper import HiristJobScraper
  classes=[NaukriJobScraper,IndeedJobScraper,CutshortJobScraper,WellfoundJobScraper,HiristJobScraper]
  portals=['naukri','indeed','cutshort','wellfound','hirist']
  for mode in [True,False]:
   with contextlib.ExitStack() as stack:
    mocks=[stack.enter_context(patch.object(cls,'run_autonomous_apply_cycle',autospec=True,return_value={'jobs_scraped':1,'jobs_targeted':1,'applications_executed':[]})) for cls in classes]
    response=self.client.post('/api/multi-portal/scrape-and-apply',json={'portals':portals,'limit':2,'max_age_days':7,'location':'User city','dry_run':mode,'excluded_companies':['Excluded']})
    self.assertEqual(response.status_code,200,response.text)
    payload=response.json()
    if mode:
     self.assertEqual(payload['jobs_targeted'],5)
     for mock in mocks:
      self.assertEqual(mock.await_args.kwargs['dry_run'],True);self.assertEqual(mock.await_args.kwargs['target_location'],'User city')
    else:
     self.assertEqual(payload['jobs_targeted'],1)
     self.assertEqual(mocks[0].await_args.kwargs['dry_run'],False);self.assertEqual(mocks[0].await_args.kwargs['target_location'],'User city')
     for sec,mock in zip(portals[1:],mocks[1:]):
      self.assertEqual(payload['portal_results'][sec]['status'],'disabled_on_hold')
      mock.assert_not_awaited()
 def test_11_ledger_delete_cleans_backups(self):
  with self.context():
   data={'to-delete':{'job_id':'to-delete','status':'failed'},'to-keep':{'job_id':'to-keep','status':'applied'}}
   for file in ['applied_jobs.json','indeed_applied_jobs.json','cutshort_applied_jobs.json','wellfound_applied_jobs.json','hirist_applied_jobs.json']:(settings.DATA_DIR/file).write_text(json.dumps(data))
  response=self.client.post('/api/jobs/applied/delete',json={'job_ids':['to-delete']});self.assertEqual(response.status_code,200,response.text)
  with self.context():
   for file in settings.DATA_DIR.glob('*applied_jobs.json'):
    data=json.loads(file.read_text());self.assertNotIn('to-delete',data);self.assertIn('to-keep',data)
 def test_12_retry_persists_outcome(self):
  from src.automation.naukri_scraper import NaukriJobScraper
  from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
  with self.context():
   NaukriJobScraper().save_applied_ledger({'retry-me':{'job_id':'retry-me','title':'Role','company':'Company','url':'https://jobs.example.test/role','status':'failed','retry_count':1}})
  with patch.object(NaukriAutoApplyEngine,'apply_to_job',new=AsyncMock(return_value={'status':'applied','path':'test','message':'mocked'})) as apply:
   response=self.client.post('/api/jobs/retry-failed',json={'dry_run':True})
   self.assertEqual(response.status_code,200,response.text);self.assertEqual(apply.await_count,1);self.assertTrue(apply.await_args.kwargs['dry_run'])
  with self.context():
   ledger=NaukriJobScraper().load_applied_ledger();self.assertEqual(ledger['retry-me']['status'],'dry_run_verified');self.assertEqual(ledger['retry-me']['retry_count'],2)
 def test_13_sso_import_all_portals(self):
  for portal in ['naukri','bayt','indeed','cutshort','wellfound','hirist']:
   response=self.client.post('/api/sso/import',json={'platform':portal,'raw_data':json.dumps({'cookies':[],'origins':[{'origin':'https://login.example.test','localStorage':[]}]})})
   self.assertEqual(response.status_code,200,response.text);self.assertEqual(response.json()['status'],'success')
  response=self.client.get('/api/sso/status');self.assertEqual(response.status_code,200)
 def test_14_sso_bootstrap_tasks_are_per_user(self):
  from src.api import main
  async def scenario():
   gate=asyncio.Event()
   async def fake(*args):await gate.wait();return {'status':'test','message':'mocked'}
   with patch.object(main,'safe_playwright_exec',new=fake):
    with self.context():
     await main.run_sso_bootstrap_api(main.SSOBootstrapRequest(platform='naukri'))
     await asyncio.sleep(0)
     first_key=(self.uid,'naukri');self.assertIn(first_key,main._active_sso_tasks)
    other=TestClient(app);email='sso-'+uuid.uuid4().hex+'@example.test';other.post('/api/auth/register',json={'name':'Other','email':email,'password':'other-test-password'})
    uid=identify(other.cookies.get(COOKIE))['id'];a=current_user.set(uid);b=current_settings.set(load_user_settings(uid))
    try:
     response=await main.run_sso_bootstrap_api(main.SSOBootstrapRequest(platform='naukri'));self.assertEqual(response['status'],'launched');self.assertIn((uid,'naukri'),main._active_sso_tasks)
    finally:current_settings.reset(b);current_user.reset(a)
    tasks=list(main._active_sso_tasks.values());gate.set();await asyncio.gather(*tasks);self.assertFalse(main._active_sso_tasks)
  asyncio.run(scenario())
 def test_15_full_outreach_local_draft(self):
  from src.integrations.ollama_client import OllamaClient
  with patch.object(OllamaClient,'generate_json',new=AsyncMock(return_value={'pain_point':'Durable scheduling','selected_project_id':'my-project'})),patch.object(OllamaClient,'generate',new=AsyncMock(side_effect=['Dear Hiring Team,\n\nMy saved summary.\n\nMy project evidence.\n\nPlease contact me.','Hi Hiring Lead, could we discuss the role?'])):
   response=self.client.post('/api/outreach/generate',json={'name':'Hiring Lead','email':'hiring@example.test','company':'User target','location':'User city','jd':'Python scheduling developer'})
  self.assertEqual(response.status_code,200,response.text);data=response.json();self.assertEqual(data['draft_status'],'local_draft_saved');self.assertEqual(data['matched_project'],'Scheduling tool');self.assertIn('Hiring Lead',data['direct_message'])
  with self.context():self.assertTrue(list((settings.DATA_DIR/'drafts').glob('*.eml')))
 def test_16_crm_local_persistence(self):
  from src.integrations.apollo_client import LeadContact
  from src.integrations.google_sheets import GoogleSheetsCRM
  with self.context():
   crm=GoogleSheetsCRM();lead=LeadContact(first_name='Test',last_name='Lead',full_name='Test Lead',title='Engineering Lead',email='lead@example.test',company_name='User target',company_domain='target.example.test',location='User city',source='test')
   self.assertEqual(crm.append_leads([lead]),1)
  result=self.client.get('/api/leads/list');self.assertEqual(result.status_code,200);self.assertTrue(any(lead['email']=='lead@example.test' for lead in result.json()['leads']))
 def test_17_simulator_reset_scopes(self):
  from src.agents.simulator.negotiation_engine import NegotiationSimulatorEngine
  from src.api.main import sim_sessions
  with patch.object(NegotiationSimulatorEngine,'evaluate_candidate_response',new=AsyncMock(return_value={'overall_score':50})),patch.object(NegotiationSimulatorEngine,'generate_recruiter_counter',new=AsyncMock(return_value='Mock recruiter')):
   result=self.client.post('/api/negotiation/chat',json={'scenario':'pune_gcc','message':'My target'});self.assertEqual(result.status_code,200)
  self.assertIn((self.uid,'pune_gcc'),sim_sessions)
  self.assertEqual(self.client.post('/api/negotiation/reset',json={'scenario':'pune_gcc'}).status_code,200);self.assertNotIn((self.uid,'pune_gcc'),sim_sessions)
 def test_18_cli_dynamic_examples(self):
  from src.agents.resume_tailor.cli import sample_jd
  from src.agents.simulator.cli import benchmark_scripts
  with self.context():
   self.assertIn('Python',sample_jd());scripts=benchmark_scripts(ProfileRepository().legacy_profile());self.assertIn('12 LPA',scripts['pune_ideal'])
 def test_19_screenshot_url_and_mime(self):
  from src.api.main import private_asset_url
  with self.context():
   proof=settings.SCREENSHOTS_DIR/'proof.png';proof.write_bytes(b'PNG fixture');url=private_asset_url(proof);self.assertEqual(url,'/screenshots/proof.png')
  response=self.client.get(url);self.assertEqual(response.status_code,200);self.assertTrue(response.headers['content-type'].startswith('image/png'))
 def test_20_scheduler_uses_selected_portals_and_mode(self):
  from src.automation.hourly_apply_cron import HourlyApplyCron
  async def scenario():
   with self.context():
    cron=HourlyApplyCron();cycle=AsyncMock(return_value={'jobs_scraped':0});cron.run_single_cycle=cycle;cron._send_email_report=AsyncMock(return_value=False)
    result=cron.start(['indeed']);self.assertEqual(result['status'],'started');await asyncio.sleep(0.05);self.assertEqual(cycle.await_count,1);self.assertTrue(cycle.await_args.kwargs['dry_run']);self.assertEqual(cycle.await_args.kwargs['portals'],['indeed']);cron.stop()
    try:await cron._task
    except asyncio.CancelledError:pass
  asyncio.run(scenario())
 def test_21_document_graph_complete(self):
  from src.agents.resume_tailor.tailor_graph import DynamicResumeTailorAgent
  from src.integrations.ollama_client import OllamaClient
  with self.context(),patch.object(OllamaClient,'generate_json',new=AsyncMock(return_value={'required_tech':['Python'],'primary_focus':'multi_agent','company_name':'User target','location':'User city'})),patch.object(OllamaClient,'generate',new=AsyncMock(return_value='User summary based on scheduling project.')):
   agent=DynamicResumeTailorAgent();result=asyncio.run(agent.tailor_resume('Python durable scheduling','User target','User city'))
   path=Path(result['pdf_path']);self.assertTrue(path.exists());self.assertIn('Workflow User',result['tailored_markdown']);self.assertIn('Built durable queues',result['tailored_markdown']);self.assertNotIn('NEVER-SEND-THIS-SECRET',result['tailored_markdown'])
   # Both supported PDF engines failed only if the documented HTML fallback is returned.
   self.assertIn(result['status'],['pdf_compiled','pdf_compiled_playwright','html_compiled_fallback'])
   print('DOCUMENT_ENGINE_RESULT:',result['status'])

 def test_22_real_browser_ats_modes_and_fields(self):
  from playwright.async_api import async_playwright
  from src.automation.ats_engine import AdaptiveExternalApplyEngine
  async def scenario():
   async with async_playwright() as p:
    browser=await p.chromium.launch(headless=True)
    try:
     for dry_run in [True,False]:
      page=await browser.new_page()
      await page.route('**/*',lambda route:route.fulfill(status=200,content_type='text/html',body='<html><title>Offline ATS fixture</title><form onsubmit="event.preventDefault();window.submitted=true;document.getElementById(\'result\').innerText=\'Thank you for applying\'"><input name="fullName"><input name="email" type="email"><input name="notice"><input name="salary"><input type="file" name="resume"><button type="submit">Submit Application</button></form><div id="result"></div></html>'))
      await page.goto('https://fixture.example.test/application')
      repo=ProfileRepository();profile=repo.load();resume=settings.GENERATED_RESUMES_DIR/'fixture.pdf';resume.write_bytes(b'%PDF-1.4 fixture')
      engine=AdaptiveExternalApplyEngine(page,profile)
      result=await engine.apply_adaptively(resume,dry_run=dry_run)
      self.assertEqual(result['status'],'applied',result)
      self.assertEqual(await page.locator('[name=fullName]').input_value(),'Workflow User')
      self.assertEqual(await page.locator('[name=notice]').input_value(),'30 days')
      self.assertEqual(await page.locator('[name=salary]').input_value(),'12')
      self.assertEqual(bool(await page.evaluate('window.submitted')),not dry_run)
      await page.close()
    finally:await browser.close()
  with self.context():asyncio.run(scenario())
 def test_23_naukri_dedup_and_retry_execution(self):
  from src.automation.naukri_scraper import NaukriJobScraper
  from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
  with self.context():
   scraper=NaukriJobScraper();scraper.save_applied_ledger({'done':{'status':'applied'},'exhausted':{'status':'failed','retry_count':3},'retry':{'status':'failed','retry_count':1}})
   jobs=[{'job_id':jid,'title':'Role','company':'Allowed','location':'User city','url':'https://jobs.example.test/'+jid} for jid in ['done','exhausted','retry']]
   with patch.object(scraper,'scrape_recent_jobs',new=AsyncMock(return_value=jobs)),patch.object(NaukriAutoApplyEngine,'apply_to_job',new=AsyncMock(return_value={'status':'applied'})) as apply:
    result=asyncio.run(scraper.run_autonomous_apply_cycle(dry_run=True))
    self.assertEqual(apply.await_count,1);self.assertTrue(apply.await_args.kwargs['job_url'].endswith('/retry'));self.assertEqual(result['jobs_targeted'],1)
 def test_24_legacy_master_runner_is_offline(self):
  from tests.run_all_verifications import SUITES
  self.assertEqual([module for _,module in SUITES],["tests.test_user_isolation","tests.test_workflow_compatibility","tests.test_phase1_hardening","tests.test_phase2_sqlite_queue"])
 def test_25_qa_resolve_reapply_and_remove(self):
  from src.automation.pending_questions_manager import PendingQuestionsManager
  from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
  with self.context():PendingQuestionsManager().add_pending_question('question-job','Role','Company','https://jobs.example.test/q','User city','May we contact you?',['Yes','No'])
  with patch.object(NaukriAutoApplyEngine,'apply_to_job',new=AsyncMock(return_value={'status':'applied','message':'mocked'})) as apply:
   response=self.client.post('/api/naukri/resolve-question',json={'job_id':'question-job','question':'May we contact you?','answer':'No','dry_run':True})
   self.assertEqual(response.status_code,200,response.text);self.assertEqual(response.json()['status'],'resolved_and_applied');self.assertEqual(apply.await_count,1)
  with self.context():self.assertNotIn('question-job',PendingQuestionsManager().load_pending());self.assertEqual(ProfileRepository().get_answer('May we contact you?',['Yes','No']),'No')

if __name__=='__main__':unittest.main()

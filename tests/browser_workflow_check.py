import argparse,base64,json,time
from pathlib import Path
from playwright.sync_api import sync_playwright
parser=argparse.ArgumentParser();parser.add_argument('--base-url',default='http://127.0.0.1:8011');parser.add_argument('--storage-root',required=True);args=parser.parse_args()
with sync_playwright() as p:
 browser=p.chromium.launch(headless=True);context=browser.new_context();page=context.new_page();errors=[];page.on('pageerror',lambda error:errors.append(str(error)));page.on('dialog',lambda dialog:dialog.accept())
 page.route('**/api/status',lambda route:route.fulfill(json={'status':'operational','llm_tier':'Offline browser test','gulf_window_active':False}))
 page.goto(args.base_url+'/login',wait_until='domcontentloaded');email='browser-workflow-'+str(time.time_ns())+'@example.test'
 page.locator('#name').fill('Browser Workflow User');page.locator('#email').fill(email);page.locator('#password').fill('browser-workflow-password');page.get_by_role('button',name='Create account',exact=True).click();page.wait_for_url(args.base_url+'/');page.wait_for_function("accountPanelReady === true")
 assert page.locator('#complete-profile,#service-settings').count()==0
 assert page.evaluate('document.body.firstElementChild.tagName')=='HEADER'
 page.locator('button[data-tab=profile]').click()
 page.locator('#user-keywords').fill('Python developer, Backend engineer');page.locator('#user-targets').fill('User city; Remote');page.locator('#user-skills').fill('Python, SQL');page.locator('#user-employer').fill('User employer');page.locator('#user-degree').fill('User qualification')
 page.locator('#preferences-form button[type=submit]').click();page.wait_for_function("document.querySelector('#preferences-message').textContent==='Saved to your account.'")
 page.locator('#add-project').click();page.locator('[data-project-field=name]').fill('User project');page.locator('[data-project-field=role]').fill('Developer');page.locator('[data-project-field=description]').fill('A project entered through the form.');page.locator('[data-project-field=stack]').fill('Python, SQL')
 page.locator('#projects-form button[type=submit]').click();page.wait_for_function("document.querySelector('#projects-message').textContent==='Saved to your account.'")
 saved=page.request.get(args.base_url+'/api/profile').json();assert saved['preferences']['keywords']==['Python developer','Backend engineer'];assert saved['projects'][0]['name']=='User project';assert saved['projects'][0]['id']
 page.reload(wait_until='domcontentloaded');page.wait_for_function('accountPanelReady===true');page.locator('button[data-tab=profile]').click();assert page.locator('#user-employer').input_value()=='User employer';assert page.locator('[data-project-field=name]').input_value()=='User project'
 page.locator('button[data-tab=admin-apis]').click();page.locator('#worker-interval').fill('90');page.locator('#worker-limit').fill('3');page.locator('#worker-settings-form button[type=submit]').click();page.wait_for_function("document.querySelector('#worker-message').textContent==='Saved to your account.'");assert page.request.get(args.base_url+'/api/settings/worker').json()['CRON_INTERVAL_SECONDS']==5400
 page.locator('button[data-tab=profile]').click();page.locator('#preferences-form').screenshot(path=str(Path(args.storage_root).parent/'profile-form-preview.png'))
 page.set_viewport_size({'width':390,'height':844});page.locator('#preferences-form').scroll_into_view_if_needed();assert page.locator('#preferences-form').evaluate('el=>el.scrollWidth<=el.clientWidth+2');assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+2')
 page.set_viewport_size({'width':1440,'height':1000})
 uid=page.request.get(args.base_url+'/api/auth/me').json()['id'];directory=Path(args.storage_root)/'users'/uid
 for tab in page.locator('button.tab-btn').all():tab.click();page.wait_for_timeout(70)
 page.locator('button[data-tab=profile]').click();page.wait_for_function("document.querySelector('#profile-fullname').value==='Browser Workflow User'")
 page.locator('#profile-summary').fill('A summary entered through the original profile form.');page.locator('#profile-notice-days').fill('0');page.locator('#btn-save-profile-top').click()
 page.wait_for_function("currentProfileData.summary==='A summary entered through the original profile form.'")
 page.reload(wait_until='domcontentloaded');page.locator('button[data-tab=profile]').click();page.wait_for_function("document.querySelector('#profile-summary').value==='A summary entered through the original profile form.'")
 assert page.locator('#profile-notice-days').input_value()=='0'
 proof=directory/'logs'/'ui-proof.png';proof.parent.mkdir(exist_ok=True,parents=True);proof.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+afooAAAAASUVORK5CYII='))
 ledger=directory/'data'/'applied_jobs.json';ledger.write_text(json.dumps({'ui-job':{'job_id':'ui-job','title':'UI Role','company':'UI Company','url':'https://jobs.example.test/ui','status':'applied','dry_run':True,'proof_screenshot':str(proof)}}),encoding='utf-8')
 page.locator('button[data-tab=autoapply]').click();page.wait_for_function("document.querySelectorAll('.ledger-job-checkbox').length===1")
 checkbox=page.locator('.ledger-job-checkbox');assert checkbox.input_value()=='ui-job';prooflink=page.locator('a[href="/logs/ui-proof.png"]').first;assert prooflink.count()==1
 assert page.request.get(args.base_url+prooflink.get_attribute('href')).status==200
 checkbox.check();page.locator('#btn-delete-selected').click();page.wait_for_function("document.querySelectorAll('.ledger-job-checkbox').length===0")
 assert json.loads(ledger.read_text())=={}
 page.locator('button[data-tab=simulator]').click();page.evaluate('resetSimulator()');assert page.locator('#sim-messages').inner_text().strip()
 page.evaluate("setApplyPreset('mock_workday')");assert page.locator('#apply-url').input_value()==args.base_url+'/demo/ats'
 assert page.request.get(args.base_url+'/demo/ats').status==200
 assert not errors,errors
 print('PASS: all navigation tabs, original profile save and reload, zero-day notice, ledger selection/deletion, private proof links, simulator reset, dynamic local demo. JavaScript errors: 0')
 context.close();browser.close()

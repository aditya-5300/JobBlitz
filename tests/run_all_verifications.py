"""Offline acceptance runner: temporary accounts; external integrations mocked.
Run manually authenticated live-portal scripts separately only when desired.
"""
import subprocess
import sys
from pathlib import Path
PROJECT_ROOT=Path(__file__).resolve().parent.parent
SUITES=[('User isolation','tests.test_user_isolation'),('Workflow compatibility','tests.test_workflow_compatibility'),('Phase 1 hardening','tests.test_phase1_hardening'),('Phase 2 SQLite queue','tests.test_phase2_sqlite_queue')]
def run_suite(name,module):
    result=subprocess.run([sys.executable,'-m','unittest',module,'-v'],cwd=PROJECT_ROOT,capture_output=True,text=True,encoding='utf-8',errors='replace')
    print(result.stdout)
    if result.stderr:print(result.stderr)
    return result.returncode==0,result.stdout,result.stderr

def main():
    # One process allows the compatibility suite to verify that multiple accounts
    # and multiple workflows coexist without shared state leaking between tests.
    result=subprocess.run([sys.executable,'-m','unittest',*(module for _,module in SUITES),'-v'],cwd=PROJECT_ROOT)
    print('OVERALL: '+('ALL TESTS PASSED' if result.returncode==0 else 'SOME TESTS FAILED'))
    return result.returncode
if __name__=='__main__':raise SystemExit(main())

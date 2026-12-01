"""Run a command within a verified local account, without shared data fallbacks."""
import getpass,hmac,runpy,sys
from src.core.accounts import db,password_hash
from src.core.user_context import current_user,current_settings
from config.settings import load_user_settings

def main():
    if len(sys.argv)<2: raise SystemExit("Usage: python -m src.core.user_cli module [arguments]")
    module=sys.argv[1]
    if not module.startswith(("src.automation.","src.agents.")): raise SystemExit("Unsupported module")
    email=input("Account email: ").strip().lower();password=getpass.getpass("Account password: ")
    with db() as c: row=c.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
    actual=password_hash(password,row["salt"] if row else "00"*16)
    if not row or not hmac.compare_digest(actual,row["password"]): raise SystemExit("Invalid account credentials")
    current_user.set(row["id"]);current_settings.set(load_user_settings(row["id"]))
    sys.argv=sys.argv[1:];runpy.run_module(module,run_name="__main__")
if __name__=="__main__":main()

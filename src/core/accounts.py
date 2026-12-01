"""Local accounts with salted password hashes and revocable, expiring sessions."""
import hashlib, hmac, json, secrets, sqlite3, time
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from src.core.user_context import STORAGE_ROOT
router = APIRouter(prefix="/api/auth")
COOKIE = "job_hunt_session"
class AccountConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try: return super().__exit__(*args)
        finally: self.close()

def db():
    """Open the SQLite accounts database and ensure schema tables exist."""
    STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(STORAGE_ROOT / "accounts.sqlite3", timeout=15,factory=AccountConnection)
    conn.row_factory = sqlite3.Row
    conn.executescript("""CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,email TEXT UNIQUE NOT NULL,name TEXT NOT NULL,salt TEXT NOT NULL,password TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY,user_id TEXT NOT NULL,expires REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS attempts(client TEXT,at REAL);""")
    return conn

def identify(token):
    """Resolve a raw session cookie token (hashed before lookup) to an active user dict."""
    if not token: return None
    with db() as c:
        row = c.execute("SELECT u.id,u.email,u.name FROM sessions s JOIN users u ON s.user_id=u.id WHERE s.token=? AND s.expires>?", (hashlib.sha256(token.encode()).hexdigest(),time.time())).fetchone()
    return dict(row) if row else None

def password_hash(password,salt):
    """Derive a salted PBKDF2-HMAC-SHA256 password digest (600,000 iterations)."""
    return hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),600000).hex()

@router.post("/{action}")
async def account(action: str, request: Request):
    """Handle user registration, login, and logout with rate limiting and HttpOnly session cookies."""
    if action == "logout":
        token=request.cookies.get(COOKIE, "")
        with db() as c: c.execute("DELETE FROM sessions WHERE token=?",(hashlib.sha256(token.encode()).hexdigest(),))
        response=JSONResponse({"status":"signed_out"}); response.delete_cookie(COOKIE); return response
    if action not in {"register","login"}: return JSONResponse({"detail":"Unknown action"},404)
    data=await request.json()
    email=str(data.get("email", "")).strip().lower(); password=str(data.get("password", "")); name=str(data.get("name", "")).strip()
    if len(email)>254 or "@" not in email or len(password)>1024:
        return JSONResponse({"detail":"Enter a valid email and password"},400)
    client=request.client.host if request.client else "local"
    # Sliding 15-minute window rate limiter (max 20 auth attempts per client IP)
    with db() as c:
        c.execute("DELETE FROM attempts WHERE at<?",(time.time()-900,))
        if c.execute("SELECT count(*) FROM attempts WHERE client=?",(client,)).fetchone()[0]>=20:
            return JSONResponse({"detail":"Too many attempts. Try again in 15 minutes."},429)
        c.execute("INSERT INTO attempts VALUES (?,?)",(client,time.time()))
    if action=="register":
        if len(password)<12 or not name or len(name)>120: return JSONResponse({"detail":"Enter your name and a password of at least 12 characters"},400)
        uid=secrets.token_hex(16); salt=secrets.token_hex(16)
        try:
            with db() as c: c.execute("INSERT INTO users VALUES (?,?,?,?,?)",(uid,email,name,salt,password_hash(password,salt)))
        except sqlite3.IntegrityError: return JSONResponse({"detail":"Unable to create account with this email"},400)
    else:
        with db() as c: row=c.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
        # Always compute hash even for unknown emails to prevent timing-based user enumeration
        actual=password_hash(password,row["salt"] if row else "00"*16)
        if not row or not hmac.compare_digest(actual,row["password"]): return JSONResponse({"detail":"Invalid email or password"},401)
        uid=row["id"]
    token=secrets.token_urlsafe(32)
    with db() as c:
        c.execute("DELETE FROM sessions WHERE expires<?",(time.time(),))
        c.execute("INSERT INTO sessions VALUES (?,?,?)",(hashlib.sha256(token.encode()).hexdigest(),uid,time.time()+604800))
    response=JSONResponse({"status":"signed_in"})
    response.set_cookie(COOKIE,token,httponly=True,samesite="strict",secure=request.url.scheme=="https",max_age=604800)
    return response

@router.get("/me")
async def me(request:Request):
    user=identify(request.cookies.get(COOKIE))
    return JSONResponse(user or {"detail":"Sign in required"},200 if user else 401)

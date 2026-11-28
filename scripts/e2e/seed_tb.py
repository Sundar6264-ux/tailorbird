import sys, os
from pathlib import Path
sys.path.insert(0, "/home/sundar/tailorbird-web"); os.chdir("/home/sundar/tailorbird-web")
import app.db as d
d.DB_PATH = Path(os.environ["E2E_TB_DB"])
from app import accounts
conn = d.get_connection()
for slug, pw, admin, email in (("boss", "boss-pass-123", 1, "boss@example.com"), ("oldtb", "oldtb-pass-123", 0, "oldtb@example.com")):
    salt, h = accounts.hash_password(pw)
    conn.execute("INSERT OR IGNORE INTO accounts (slug,label,username,salt_b64,password_hash_b64,created_at,email,is_admin) VALUES (?,?,?,?,?,?,?,?)",
                 (slug, slug.title(), slug, salt, h, "2026-01-01 00:00:00", email, admin))
conn.commit(); print("seeded tb")

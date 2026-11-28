import sys, os
from pathlib import Path
sys.path.insert(0, "/home/sundar/tailorbird-web"); os.chdir("/home/sundar/tailorbird-web")
import app.db as d
d.DB_PATH = Path(os.environ["E2E_TB_DB"])
from tests.ats_fakes import FakeTransport
from app.ats import net
MODE = Path(os.environ["E2E_MODE_FILE"])
class ModeTransport(FakeTransport):
    async def request(self, provider, method, url, **kw):
        if method == "POST":
            m = MODE.read_text().strip() if MODE.exists() else ""
            self.post_exc = net.MaybeSent("ReadTimeout") if m == "uncertain" else None
        return await super().request(provider, method, url, **kw)
net.set_transport(ModeTransport())
import uvicorn
uvicorn.run("app.main:fastapi_app", host="127.0.0.1", port=18731, log_level="warning")

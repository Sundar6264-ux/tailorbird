import sys, os
from pathlib import Path
sys.path.insert(0, "/home/sundar/tailorbird-web"); os.chdir("/home/sundar/tailorbird-web")
import app.db as d
d.DB_PATH = Path(os.environ["E2E_TB_DB"])
import uvicorn
uvicorn.run("app.main:fastapi_app", host="127.0.0.1", port=18731, log_level="warning")

import sys, os, json, tempfile
from pathlib import Path
sys.path.insert(0, "/home/sundar/tailorbird-web"); os.chdir("/home/sundar/tailorbird-web")
import app.db as d
d.DB_PATH = Path(os.environ["E2E_TB_DB"])
d.init_db()
from app.identity import service, store
from app.workspace import applications as apps, readiness, screening, crypto
from app.ats import credentials
from tests.base import RESUME
PW = "a long password 123"
tmp = os.environ["E2E_PDF_DIR"]; Path(tmp).mkdir(exist_ok=True); Path(tmp, "Acme_Senior.pdf").write_bytes(b"%PDF-1.4 e2e resume")
iid = store.create_identity("ats@example.com", PW, "Ada Ats"); store.mark_email_verified(iid, "ats@example.com")
ident = store.get_identity(iid)
service.approve_access(iid, "tailorbird", actor="seed"); service.approve_access(iid, "jobportal", actor="seed")
slug = store.get_link(iid, "tailorbird")["legacy_user_id"]
conn = d.get_connection()
conn.execute("INSERT INTO resumes (slug, data_json, updated_at, owner_account_slug) VALUES ('ada-resume', ?, 'x', ?)", (json.dumps(RESUME), slug))
conn.execute("INSERT INTO account_resumes (account_slug, resume_slug, permission) VALUES (?, 'ada-resume', 'edit')", (slug,)); conn.commit()
for k, v in (("legal_name", "Ada Ats"), ("email", "ats@example.com"), ("phone", "555 0100"), ("country", "US"), ("city", "Austin"),
             ("work_authorization", "Yes"), ("sponsorship_required", "No"), ("relocation", "Yes"), ("remote_preference", "Remote"),
             ("salary_expectation", "150000 USD"), ("start_date", "Now")):
    screening.set_answer(iid, k, v)
credentials.add("greenhouse", "acme", "gh-e2e-key-1234", created_by="seed")
ids = []
for n in (1,):
    job = {"source_url": os.environ["JOB_URL"], "ats_provider": "other", "ats_job_id": str(100 + n), "employer": "Acme Corp",
           "title": f"Backend Engineer {n}", "location": "Remote, US", "description": "We build payment systems. " + "You will design services. " * 15}
    a = apps.create_from_intake(iid, apps.stage_intake(iid, "jobportal", job), "ada-resume", "Ada")["application"]
    rid = f"rq{n}"
    conn.execute("INSERT INTO runs (request_id, created_at, updated_at, login_kind, account_slug, resume_slug, resume_snapshot_json, to_email, processing_mode, fit_floor, rescore, thinking_effort, api_key_source, session_dir, status, output_dir) "
                 "VALUES (?, 'x', 'x', 'account', NULL, 'ada-resume', '{}', 'a@b.c', 'batch', 60, 0, 'high', 'own', ?, 'done', ?)", (rid, tmp, tmp)); conn.commit()
    a = apps.transition(a["id"], "tailoring_queued", expected_version=a["version"], run_request_id=rid, run_job_stem="x", artifact_generation=1)
    a = apps.transition(a["id"], "resume_ready", expected_version=a["version"], tailored_pdf="Acme_Senior.pdf", fit_score=90)
    screening.set_application_answer(a["id"], "why_company", "Payments at scale"); screening.set_application_answer(a["id"], "why_role", "Backend fit")
    a = readiness.refresh(a); a = readiness.mark_reviewed(a, expected_version=a["version"]); ids.append(a["id"])
print(json.dumps(ids))

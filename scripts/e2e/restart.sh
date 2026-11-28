#!/bin/bash
# restart the temp E2E stack with a fresh data dir
SP="$(cd "$(dirname "$0")/.." && pwd)"          # scripts/, so $SP/e2e is this folder
[ -f tb.pid ] && kill $(cat tb.pid) 2>/dev/null; [ -f jp.pid ] && kill $(cat jp.pid) 2>/dev/null; sleep 1
cd $SP/e2e && rm -rf data && mkdir data
[ -f secret.txt ] || python3 -c "import secrets;print(secrets.token_urlsafe(40))" > secret.txt
SECRET=$(cat secret.txt)
COMMON="FLOCKARA_FLAGS=unified_identity=on,workspace_navigation=on,application_queue=on,screening_profile=on FLOCKARA_SHARED_SECRET=$SECRET FLOCKARA_ORIGIN=http://localhost:18731 FLOCKARA_JOBPORTAL_ORIGIN=http://127.0.0.1:18811"
# run_e2e.py expects Tailorbird auto approval; the other runs approve as admin. The real .env
# would otherwise leak its own setting in (python-dotenv never overrides a set variable).
env $COMMON FLOCKARA_TAILORBIRD_AUTO_APPROVE=${E2E_AUTO_APPROVE:-0} FLOCKARA_COOKIE_SECURE=0 FLOCKARA_JOBPORTAL_INTERNAL_URL=http://127.0.0.1:18811 SMTP_HOST= E2E_TB_DB=$SP/e2e/data/tb.db \
  nohup /home/sundar/tailorbird-web/venv/bin/python tb_launch.py > tb.log 2>&1 &
echo $! > $SP/e2e/tb.pid
cd /home/sundar/job-portal
env $COMMON FLOCKARA_INTERNAL_URL=http://localhost:18731 JOBPORTAL_DB=$SP/e2e/data/jp.db JOBPORTAL_SESSION_SECRET_FILE=$SP/e2e/data/jp.secret JOBPORTAL_LOG_FILE=$SP/e2e/data/jp.log JOBPORTAL_WEB_PORT=18811 SMTP_HOST= \
  nohup venv/bin/python -m job_portal web > $SP/e2e/jp.log 2>&1 &
echo $! > $SP/e2e/jp.pid
sleep 6
cd $SP/e2e && E2E_TB_DB=$SP/e2e/data/tb.db /home/sundar/tailorbird-web/venv/bin/python seed_tb.py
cd /home/sundar/job-portal && JOBPORTAL_DB=$SP/e2e/data/jp.db venv/bin/python -c "
from job_portal import accounts, config, db
c = db.connect(config.load().db_path); accounts.create(c, 'oldjp', 'oldjp-pass-123', email='oldjp@example.com')"

cd /home/sundar/job-portal && JOBPORTAL_DB=$SP/e2e/data/jp.db venv/bin/python -c "
from job_portal import config, db
c = db.connect(config.load().db_path)
c.execute(\"INSERT INTO postings (id, source_ats, board_token, external_id, title, company_name, locations, workplace_type, description_html, apply_url, first_seen_at, last_seen_at, content_hash) VALUES (7,'greenhouse','acme','g-9','Senior Backend Engineer','Acme Corp','[\\\"Remote, US\\\"]','remote','<p>We build payment systems. \" + 'You will design services and own reliability. '*12 + \"</p>','https://boards.greenhouse.io/acme/jobs/9','x','x','h')\")
c.commit()"

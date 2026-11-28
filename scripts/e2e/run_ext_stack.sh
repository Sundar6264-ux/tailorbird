#!/bin/bash
# Throwaway stack for run_ext.py: Flockara on :18731 with the browser_assist flag on, and the extension's own
# fixtures served on :19000 as the "employer" site. Temporary database; outbound mail off.
SP="$(cd "$(dirname "$0")" && pwd)"
for port in 18731 19000; do pid=$(ss -ltnp 2>/dev/null | grep ":$port " | grep -o 'pid=[0-9]*' | cut -d= -f2 | head -1); [ -n "$pid" ] && kill $pid; done
sleep 1
cd "$SP" && rm -rf data pdf && mkdir -p data pdf shots
export E2E_TB_DB=$SP/data/tb.db E2E_PDF_DIR=$SP/pdf JOB_URL=http://localhost:19000/greenhouse.html
echo "$SP/data/tb.db" > db_path.txt
/home/sundar/tailorbird-web/venv/bin/python seed_ext.py > ids.json
env FLOCKARA_FLAGS=unified_identity=on,workspace_navigation=on,application_queue=on,screening_profile=on,browser_assist=on \
    FLOCKARA_EXTENSION_IDS=goejikajbfbfggnfanaeekidojldafpl FLOCKARA_ASSIST_ALLOW_LOCAL=1 FLOCKARA_ORIGIN=http://localhost:18731 \
    FLOCKARA_COOKIE_SECURE=0 FLOCKARA_TAILORBIRD_AUTO_APPROVE=0 SMTP_HOST= E2E_TB_DB=$SP/data/tb.db \
    nohup /home/sundar/tailorbird-web/venv/bin/python tb_launch_ext.py > tb.log 2>&1 &
cd /home/sundar/tailorbird-web/extension/test/fixtures && nohup python3 -m http.server 19000 --bind 127.0.0.1 > "$SP/emp.log" 2>&1 &
sleep 5
ss -ltn | grep -E ":18731 |:19000 " | wc -l

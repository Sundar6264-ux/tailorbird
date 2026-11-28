"""Shared fit intelligence, Tailorbird side (engine v2).

Covers: moment based eligibility, cost reservation and the USD caps, batched
verification (one request, independent validation, partial failure, local JSON
repair, the single correction request, timeout accounting, permanent failures,
the attempt limit), the fit worker (locked key, background key), health states,
the signed Job Portal endpoints (top five only, selected jobs first, cache hits,
states), tailoring (verification before tailoring, cache reuse, guidance),
queue isolation, the Workspace estimate, and the guidance and floor behaviour.

    ./venv/bin/python -m unittest discover -s tests -t .

Nothing here calls Anthropic. Job Portal is the REAL engine (job_portal.matching
from the sibling repository) on an in-memory database behind the signed call,
so these tests exercise the actual v2 rules and merge. The model is a scripted
fake that reads the real prompt.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import unittest
from pathlib import Path

JP_REPO = Path("/home/sundar/job-portal")
if JP_REPO.exists() and str(JP_REPO) not in sys.path:
    sys.path.append(str(JP_REPO))

from app import db, queue  # noqa: E402
from app.identity import backchannel, oauth, service, store as id_store  # noqa: E402
from app.intelligence import access, budget, config, eligibility, enrich, fit_client, guidance, store, tailor, verify  # noqa: E402
from tests.base import RESUME, AppCase, WorkspaceCase  # noqa: E402
from tests.test_workspace_flow import FakePool, sign  # noqa: E402

DASHES = "[" + chr(0x2013) + chr(0x2014) + "]"
BACKEND = {
    "contact": {"name": "Dana Rivera", "location": "Austin, TX"},
    "summary": "Backend engineer building payment APIs.",
    "skills": {"languages": ["Python", "SQL", "Go"], "tools": ["PostgreSQL", "Docker", "AWS", "Kafka"]},
    "experience": [
        {"company": "Payco", "title": "Software Engineer", "start_date": "2019-01", "end_date": "2025-06",
         "bullets": ["Built payment APIs in Python and Django on PostgreSQL.",
                     "Ran event streaming pipelines on Kafka for ledger updates.",
                     "Deployed services on AWS with Docker and Terraform."]},
    ],
    "education": [{"institution": "UT Austin", "degree": "BS", "field_of_study": "Computer Science"}],
}
JD_BACKEND = ("Requirements\n- 3+ years of experience building backend services in Python\n"
              "- Experience with PostgreSQL\n- Experience with event streaming such as Kafka\n\n"
              "Responsibilities\n- Collaborate with product managers on the roadmap\n"
              "- Manage day-to-day relationships with partner teams\n")
JD_NURSE = ("Requirements\n- Active RN license required\n- 2+ years of acute care nursing experience\n"
            "- BLS certification required\n\nResponsibilities\n- Provide patient care on a busy unit\n")
JD_OBSERV = ("Requirements\n- Experience with observability tooling such as Datadog and Prometheus\n"
             "- 3+ years of experience with Python\n- Experience with distributed tracing\n")


def _jp_db() -> sqlite3.Connection:
    from job_portal.matching import persistence
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript((JP_REPO / "job_portal" / "schema.sql").read_text())
    persistence.init_schema(conn)
    return conn


class RealJobPortal:
    """Job Portal's signed POST /flockara/fit, served by the real bridge."""

    def __init__(self):
        from job_portal.matching import bridge
        self.bridge, self.conn, self.calls, self.down = bridge, _jp_db(), [], False

    def __call__(self, url, headers, body, timeout):
        assert url.endswith("/flockara/fit"), url
        secret = oauth.derive_secret("fit")
        expected = hmac.new(secret.encode(), headers["x-flockara-timestamp"].encode() + b"." + body,
                            hashlib.sha256).hexdigest()
        assert headers["x-flockara-signature"] == expected, "bad signature"
        data = json.loads(body)
        self.calls.append(data)
        if self.down:
            raise ConnectionError("job portal down")
        return 200, self.bridge.fit_request(self.conn, data)


class U:
    def __init__(self, i=2000, o=150):
        self.input_tokens, self.output_tokens = i, o


class R:
    def __init__(self, text, stop="end_turn", usage=None):
        self.content = [type("B", (), {"type": "text", "text": text})()]
        self.usage, self.stop_reason = usage or U(), stop


def parse_prompt(prompt: str) -> dict:
    """{"evidence": [ids], "jobs": {"J1": [(req_id, cat, status, text)]}} read from the real prompt."""
    out = {"evidence": [], "jobs": {}}
    ev = re.search(r"<evidence>\n(.*?)\n</evidence>", prompt, re.S)
    if ev:
        out["evidence"] = re.findall(r"^([A-Z]\d+)\|", ev.group(1), re.M)
    jobs = re.search(r"<jobs>\n(.*?)\n</jobs>", prompt, re.S)
    if jobs:
        cur = None
        for line in jobs.group(1).splitlines():
            m = re.match(r"^(J\d+) ", line)
            if m:
                cur = m.group(1)
                out["jobs"][cur] = []
                continue
            m = re.match(r"^  ([^|\s]+)\|(\w+)\|(\w+)\|[^|]*\|(.*)$", line)
            if m and cur:
                out["jobs"][cur].append(m.groups())
    return out


class FakeClient:
    """Scripted model: one step per call, a callable (parsed prompt, params) ->
    response or an exception instance to raise. Past the script: confirm all."""

    def __init__(self, script=()):
        self.script, self.calls = list(script), []
        self.messages = self

    def create(self, **params):
        parsed = parse_prompt(params["messages"][0]["content"])
        self.calls.append({"params": params, "parsed": parsed})
        step = self.script.pop(0) if self.script else confirm_all
        if isinstance(step, BaseException):
            raise step
        return step(parsed, params)


def reply(jobs_out, stop="end_turn"):
    return R(json.dumps({"jobs": jobs_out}), stop=stop)


def ok(job, changes=(), family_ok=True):
    return {"job": job, "changes": list(changes), "conflicts": [], "family_ok": family_ok, "seniority_ok": True}


def confirm_all(parsed, params):
    return reply([ok(j) for j in parsed["jobs"]] or [ok("J1")])


def upgrade_gaps(parsed, params):
    """Marks every not shown requirement supported by the first work line."""
    work = [e for e in parsed["evidence"] if e.startswith("W")][:1]
    return reply([ok(j, [{"id": r[0], "status": "supported", "ev": work} for r in reqs if r[2] in ("not_shown", "weak")])
                  for j, reqs in parsed["jobs"].items()])


def _anthropic_error(kind):
    import anthropic
    import httpx
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    if kind == "timeout":
        return anthropic.APITimeoutError(request=req)
    return anthropic.AuthenticationError("bad key", response=httpx.Response(401, request=req), body=None)


class FitCase(AppCase):
    flags_env = "unified_identity=on,fit_intelligence=on"

    def setUp(self):
        super().setUp()
        assert str(db.DB_PATH).startswith("/tmp"), "tests must never touch a real database"
        if not (JP_REPO / "job_portal" / "matching" / "engine_v2.py").exists():
            self.skipTest("the job-portal repository (engine v2) is needed for these integration tests")
        self.jp = RealJobPortal()
        self._orig = (fit_client._post, backchannel._send)
        fit_client._post = self.jp
        self.pushed = []
        backchannel._send = lambda action, user: self.pushed.append((action, user)) or True
        self.acct = self.make_legacy_account("fituser", email="fit@example.com")
        self._env = dict(os.environ)

    def tearDown(self):
        fit_client._post, backchannel._send = self._orig
        os.environ.clear()
        os.environ.update(self._env)
        super().tearDown()

    def ledger(self):
        conn = db.get_connection()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT cost_usd, cost_basis, jobs_count FROM usage_events WHERE kind = 'fit_review' ORDER BY id")]
        finally:
            conn.close()

    def queue_rows(self, jobs, trigger="detail"):
        """Queue and claim verification rows the way tailoring does. Returns (keys, rows)."""
        got = fit_client.fits_for_resume(BACKEND, [{"ref": str(i), "title": t, "job_text": jd} for i, (t, jd) in enumerate(jobs)],
                                         include_profile=False)
        keys = []
        for i, (t, jd) in enumerate(jobs):
            fit = got["fits"][str(i)]
            k = tailor.review_key(self.acct, fit)
            store.enqueue(k, account_slug=self.acct, trigger=trigger, source="tailorbird", source_ref=str(i), jp_user=None,
                          resume_version=fit["resume_version"], job_hash=fit["job"]["content_hash"],
                          engine_version=tailor.engine_version(fit), model=config.model(),
                          inputs={"resume_text": got["resume_text"], "preferences": {}, "title": t, "job_text": jd})
            keys.append(k)
        return keys, [store.claim(k) for k in keys]


# These tests assert the built-in defaults, so a tuning value from the live .env
# (the owner runs FIT_ENRICH_TOP_N=8) must not leak in.
_ENV_TUNING = ("FIT_ENRICH_TOP_N",)
_saved_env: dict[str, str] = {}


def setUpModule():
    _saved_env.update({k: os.environ.pop(k) for k in _ENV_TUNING if k in os.environ})


def tearDownModule():
    os.environ.update(_saved_env)


class Eligibility(unittest.TestCase):
    def test_moments_not_verdicts_decide(self):
        f = {"ok": True}
        self.assertTrue(eligibility.decide(f, "tailor").eligible)
        self.assertTrue(eligibility.decide(f, "detail", auto_on=True).eligible)
        self.assertTrue(eligibility.decide(f, "search", rank=5, auto_on=True).eligible)
        self.assertEqual(eligibility.decide(f, "search", rank=6, auto_on=True).reason, "outside_top_n")
        self.assertEqual(eligibility.decide(f, "search", rank=20, auto_on=True).reason, "outside_top_n")
        self.assertEqual(eligibility.decide(f, "search", rank=1, auto_on=False).reason, "not_opted_in")
        self.assertEqual(eligibility.decide(f, "detail", auto_on=True, has_key=False).reason, "no_key")

    def test_top_n_comes_from_the_environment(self):
        os.environ["FIT_ENRICH_TOP_N"] = "2"
        try:
            self.assertEqual(eligibility.decide({"ok": 1}, "search", rank=3, auto_on=True).reason, "outside_top_n")
        finally:
            os.environ.pop("FIT_ENRICH_TOP_N")

    def test_defaults(self):
        self.assertEqual((config.enrich_top_n(), config.max_attempts(), config.account_daily_usd_cap(), config.batch_size()),
                         (5, 2, 0.25, 5))


class Budget(FitCase):
    def test_reserve_settle_and_both_caps(self):
        rid = budget.reserve(self.acct, 0.10, "t")
        self.assertEqual(self.ledger()[-1]["cost_basis"], "reserved")
        budget.settle(rid, 0.02)
        self.assertEqual((self.ledger()[-1]["cost_usd"], self.ledger()[-1]["cost_basis"]), (0.02, "actual"))
        budget.reserve(self.acct, 0.20, "t")
        with self.assertRaises(budget.CapReached) as cm:
            budget.reserve(self.acct, 0.05, "t")                       # 0.02 + 0.20 + 0.05 > 0.25
        self.assertEqual(cm.exception.which, "daily_cap_reached")
        budget.reserve(self.acct, 0.05, "t", account_cap=False)         # a tailoring run: global cap only
        os.environ["FIT_ENRICH_GLOBAL_DAILY_USD_CAP"] = "0.30"
        with self.assertRaises(budget.CapReached) as cm:
            budget.reserve(self.acct, 0.05, "t", account_cap=False)
        self.assertEqual(cm.exception.which, "globally_capped")

    def test_timeout_keeps_its_reservation_and_a_refusal_releases_it(self):
        rid = budget.reserve(self.acct, 0.03, "t")
        budget.settle(rid, None)
        self.assertEqual((self.ledger()[-1]["cost_usd"], self.ledger()[-1]["cost_basis"]), (0.03, "unknown_reserved"))
        budget.release(budget.reserve(self.acct, 0.03, "t"))
        self.assertEqual(len(self.ledger()), 1)


class EngineThroughTheBridge(FitCase):
    def test_preliminary_fit_is_v2_and_duties_never_block(self):
        fit = fit_client.fits_for_resume(BACKEND, [{"ref": "a", "title": "Backend Engineer", "job_text": JD_BACKEND}])["fits"]["a"]
        self.assertEqual(fit["schema_version"], "2")
        self.assertEqual(fit["verification"]["status"], "none")
        self.assertIn(fit["final"]["verdict"], ("good_fit", "stretch"))
        duties = [r for r in fit["requirements"] if r["category"] == "responsibility"]
        self.assertTrue(duties)
        self.assertFalse(any(r["blocking"] for r in duties))

    def test_verification_decides_a_possible_conflict(self):
        def one(v):
            return fit_client.request({"resume_json": BACKEND, "include_profile": False, "jobs": [
                {"ref": "n", "title": "Registered Nurse", "job_text": JD_NURSE, **({"verification": v} if v else {})}]})["fits"][0]["fit"]
        pre = one(None)
        self.assertEqual(pre["hard_blockers"], [])                                        # nothing verified yet
        confirmed = one({"changes": [], "conflicts": [], "family_ok": False, "seniority_ok": True})
        self.assertEqual((confirmed["final"]["verdict"], confirmed["verification"]["status"]), ("not_fit", "verified"))
        refuted = one({"changes": [], "conflicts": [], "family_ok": True, "seniority_ok": True})
        self.assertNotEqual(refuted["final"]["verdict"], "not_fit")                       # not_fit needs a verified conflict


class Verification(FitCase):
    def test_one_request_for_a_batch_each_job_validated_and_cached(self):
        keys, rows = self.queue_rows([("Backend Engineer", JD_BACKEND), ("Registered Nurse", JD_NURSE),
                                      ("Site Reliability Engineer", JD_OBSERV)])
        client = FakeClient([upgrade_gaps])
        out = verify.run_batch(rows, "sk-own", client=client)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(set(out.values()), {"completed"})
        for k in keys:
            self.assertEqual(store.result(store.get(k))["verification"]["status"], "verified")
        self.assertEqual([(r["cost_basis"], r["jobs_count"]) for r in self.ledger()], [("actual", 3)])
        p = client.calls[0]["params"]
        self.assertEqual(p["max_tokens"], config.max_output_tokens())
        evidence = re.search(r"<evidence>\n(.*?)\n</evidence>", p["messages"][0]["content"], re.S).group(1)
        self.assertNotIn("Manage day-to-day", evidence)                     # job text is never evidence
        item = p["output_config"]["format"]["schema"]["properties"]["jobs"]["items"]["properties"]
        self.assertEqual(set(item["job"]["enum"]), {"J1", "J2", "J3"})
        self.assertEqual(set(item["changes"]["items"]["properties"]["ev"]["items"]["enum"]),
                         set(client.calls[0]["parsed"]["evidence"]))
        self.assertEqual(self.pushed, [])                                     # Tailorbird's own rows are not pushed

    def test_a_job_portal_result_is_pushed_back_with_its_final_verdict(self):
        keys, rows = self.queue_rows([("Backend Engineer", JD_BACKEND)])
        rows[0].update(source="jobportal", jp_user="jp-user-1", source_ref="77")
        verify.run_batch(rows, "sk", client=FakeClient())
        (action, payload), = self.pushed
        self.assertEqual((action, payload["user"], payload["posting"], payload["status"]),
                         ("fit_enrichment", "jp-user-1", 77, "completed"))
        self.assertEqual(payload["fit"]["verification"]["status"], "verified")
        self.assertNotIn("_verify_input", payload["fit"])

    def test_cited_evidence_is_never_trimmed_to_fit_the_budget(self):
        index = {"items": [{"id": "R1", "kind": "R", "text": "Engineer at Payco (2019-01 to 2025-06)"}]
                 + [{"id": f"W{i}", "kind": "W", "text": f"Built kafka pipeline number {i} for the ledger team " * 3}
                    for i in range(1, 60)]}
        job = {"title": "Backend Engineer", "family": "backend_engineering", "level": "mid",
               "requirements": [{"id": "1", "cat": "required_skill", "text": "Experience with Kafka pipelines",
                                 "status": "supported", "ev": ["W42", "W57"]}], "possible_conflicts": []}
        prompt, _schema, _refs = verify.build_request(index, [{"ref": "k", "input": job}], max_input_tokens=1500)
        evidence = re.search(r"<evidence>\n(.*?)\n</evidence>", prompt, re.S).group(1)
        self.assertIn("W42|", evidence)
        self.assertIn("W57|", evidence)
        self.assertLess(evidence.count("\n") + 1, 60)                       # the rest was trimmed

    def test_a_missing_job_is_retried_alone_once(self):
        keys, rows = self.queue_rows([("Backend Engineer", JD_BACKEND), ("Site Reliability Engineer", JD_OBSERV)])
        client = FakeClient([lambda p, q: reply([ok("J1")]), confirm_all])
        out = verify.run_batch(rows, "sk-own", client=client)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(list(client.calls[1]["parsed"]["jobs"]), ["J1"])  # only the missing job
        self.assertEqual(set(out.values()), {"completed"})
        self.assertEqual((store.get(keys[0])["attempts"], store.get(keys[1])["attempts"]), (1, 2))

    def test_a_cut_off_reply_is_repaired_locally(self):
        keys, rows = self.queue_rows([("Backend Engineer", JD_BACKEND)])
        cut = '```json\n{"jobs":[{"job":"J1","changes":[],"conflicts":[],"family_ok":true,"seniority_ok":true}'
        client = FakeClient([lambda p, q: R(cut, stop="max_tokens")])
        self.assertEqual(verify.run_batch(rows, "sk", client=client)[keys[0]], "completed")
        self.assertEqual(len(client.calls), 1)

    def test_unrepairable_json_gets_one_compact_correction_request(self):
        keys, rows = self.queue_rows([("Site Reliability Engineer", JD_OBSERV)])
        client = FakeClient([lambda p, q: R("I think the candidate fits well."), lambda p, q: reply([ok("J1")])])
        self.assertEqual(verify.run_batch(rows, "sk", client=client)[keys[0]], "completed")
        self.assertIn("Return only the corrected JSON", client.calls[1]["params"]["messages"][0]["content"])
        self.assertNotIn("<evidence>", client.calls[1]["params"]["messages"][0]["content"])

    def test_a_timeout_then_success_bills_both_honestly(self):
        keys, rows = self.queue_rows([("Backend Engineer", JD_BACKEND)])
        client = FakeClient([_anthropic_error("timeout"), confirm_all])
        self.assertEqual(verify.run_batch(rows, "sk", client=client)[keys[0]], "completed")
        self.assertEqual([r["cost_basis"] for r in self.ledger()], ["unknown_reserved", "actual"])

    def test_a_permanent_error_is_not_retried(self):
        keys, rows = self.queue_rows([("Backend Engineer", JD_BACKEND)])
        client = FakeClient([_anthropic_error("auth"), confirm_all])
        self.assertEqual(verify.run_batch(rows, "sk", client=client)[keys[0]], "failed")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(self.ledger(), [])                                   # rejected: nothing billed

    def test_paid_attempts_never_exceed_the_limit_across_re_offers(self):
        keys, rows = self.queue_rows([("Site Reliability Engineer", JD_OBSERV)])
        client = FakeClient([lambda p, q: R("nope")] * 10)
        verify.run_batch(rows, "sk", client=client)
        for _ in range(3):                                                   # asked for again and again
            again = store.enqueue(keys[0], account_slug=self.acct, trigger="detail", source="tailorbird", source_ref="0",
                                  jp_user=None, resume_version="x", job_hash="x", engine_version="x", model="x", inputs={})
            self.assertEqual(again, "failed")
            self.assertIsNone(store.claim(keys[0]))
        self.assertEqual(len(client.calls), config.max_attempts())
        self.assertEqual(store.get(keys[0])["attempts"], config.max_attempts())

    def test_a_cap_defers_without_spending_anything(self):
        os.environ["FIT_ENRICH_ACCOUNT_DAILY_USD_CAP"] = "0.0001"
        keys, rows = self.queue_rows([("Backend Engineer", JD_BACKEND)])
        client = FakeClient()
        self.assertEqual(verify.run_batch(rows, "sk", client=client)[keys[0]], "deferred")
        self.assertEqual((client.calls, self.ledger(), store.get(keys[0])["attempts"]), ([], [], 0))

    def test_job_portal_down_defers_without_a_call(self):
        keys, rows = self.queue_rows([("Backend Engineer", JD_BACKEND)])
        self.jp.down = True
        client = FakeClient()
        self.assertEqual(verify.run_batch(rows, "sk", client=client)[keys[0]], "deferred")
        self.assertEqual((client.calls, store.get(keys[0])["attempts"]), ([], 0))


class WorkerAndKeys(FitCase):
    def test_a_locked_key_defers_and_a_consented_background_key_runs(self):
        from app import worker
        keys, _rows = self.queue_rows([("Backend Engineer", JD_BACKEND)])
        conn = db.get_connection()
        conn.execute("UPDATE fit_ai_assessment SET status = 'queued', attempts = 0 WHERE cache_key = ?", (keys[0],))
        conn.commit()
        conn.close()
        self.assertEqual(asyncio.run(worker.verify_fits({}, keys, None)), {"deferred": 1})
        self.assertEqual(store.get(keys[0])["error"], "key_locked")
        self.assertEqual(self.ledger(), [])

        self.assertTrue(access.set_auto(self.acct, True, "sk-ant-own-key"))
        conn = db.get_connection()
        stored = conn.execute("SELECT ciphertext FROM account_background_key WHERE account_slug = ?", (self.acct,)).fetchone()[0]
        conn.execute("UPDATE fit_ai_assessment SET status = 'queued' WHERE cache_key = ?", (keys[0],))
        conn.commit()
        conn.close()
        self.assertNotIn("sk-ant-own-key", stored)                         # encrypted at rest
        seen = {}
        orig = verify.run_batch
        verify.run_batch = lambda rows, key, client=None: seen.update(key=key) or {r["cache_key"]: "completed" for r in rows}
        try:
            asyncio.run(worker.verify_fits({}, keys, None))
        finally:
            verify.run_batch = orig
        self.assertEqual(seen["key"], "sk-ant-own-key")
        access.set_auto(self.acct, False)
        self.assertIsNone(access.background_key(self.acct))                  # turning it off deletes the copy

    def test_health_states(self):
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        self.assertEqual(access.health(self.acct), "disabled")
        os.environ["FLOCKARA_FLAGS"] = self.flags_env
        access.set_auto(self.acct, False)
        self.assertEqual(access.health(self.acct), "disabled")
        access.set_auto(self.acct, True)
        self.assertEqual(access.health(self.acct), "key_locked")
        access.set_auto(self.acct, True, "sk-own")
        self.assertEqual(access.health(self.acct), "ready")
        budget.reserve(self.acct, 0.249, "t")
        self.assertEqual(access.health(self.acct), "daily_cap_reached")
        os.environ["FIT_ENRICH_GLOBAL_DAILY_USD_CAP"] = "0.25"
        self.assertEqual(access.health(self.acct), "globally_capped")
        os.environ["FIT_ENRICH_GLOBAL_DAILY_USD_CAP"] = "50"
        os.environ["FIT_ENRICH_ACCOUNT_DAILY_USD_CAP"] = "5"
        for _ in range(config.provider_failure_threshold()):
            store.event("provider_fail")
        self.assertEqual(access.health(self.acct), "provider_unavailable")

    def test_verification_never_runs_on_the_tailoring_queue(self):
        from app import worker
        names = {getattr(f, "name", "") for f in worker.WorkerSettings.functions}
        self.assertNotIn("verify_fits", names)
        self.assertIn("verify_fits", {getattr(f, "name", "") for f in worker.FitWorkerSettings.functions})
        self.assertEqual(worker.FitWorkerSettings.queue_name, config.fit_queue_name())
        self.assertNotEqual(worker.FitWorkerSettings.queue_name, getattr(worker.WorkerSettings, "queue_name", "arq:queue"))


class JobPortalEndpoint(FitCase, WorkspaceCase):
    flags_env = "unified_identity=on,workspace_navigation=on,application_queue=on,fit_intelligence=on"

    def setUp(self):
        super().setUp()
        self.me = self.make_workspace_user()
        self.tb = id_store.get_link(self.me["id"], "tailorbird")["legacy_user_id"]
        service.approve_access(self.me["id"], "jobportal", actor="t")
        self.jp_slug = id_store.get_link(self.me["id"], "jobportal")["legacy_user_id"]
        self.pool = FakePool()
        self._get_pool = queue.get_pool

        async def pool():
            return self.pool
        queue.get_pool = pool
        access.set_auto(self.tb, True, "sk-own-bg")
        from job_portal.matching import engine_v2
        self.engine = engine_v2.engine_version_string()

    def tearDown(self):
        queue.get_pool = self._get_pool
        super().tearDown()

    def post(self, path, payload):
        body = json.dumps(payload).encode()
        return self.client.post(path, content=body, headers=sign(body))

    def offer(self, cands, trigger="search"):
        return self.post("/api/workspace/fit/enrich", {
            "legacy_user_id": self.jp_slug, "trigger": trigger, "resume_text": "Backend engineer. Built APIs in Python.",
            "resume_version": "rv-search", "engine_version": self.engine, "preferences": {}, "candidates": cands})

    @staticmethod
    def cand(pid, rank):
        return {"posting_id": pid, "rank": rank, "job_hash": f"jh{pid}", "title": "Backend Engineer", "relative_score": 90}

    def test_only_the_top_five_are_queued_and_only_on_the_fit_queue(self):
        r = self.offer([self.cand(i, i) for i in range(1, 9)])
        st = {x["posting_id"]: (x["status"], x.get("reason")) for x in r.json()["results"]}
        self.assertEqual(sorted(p for p, s in st.items() if s[0] == "pending"), [1, 2, 3, 4, 5])
        self.assertEqual({st[p] for p in (6, 7, 8)}, {("ineligible", "outside_top_n")})
        self.assertEqual(r.json()["state"], "ready")
        self.assertEqual(len(self.pool.calls), 1)
        (fn, keys, secret), kw = self.pool.calls[0]
        self.assertEqual((fn, len(keys), kw["_queue_name"]), ("verify_fits", 5, "arq:fit"))
        self.assertIsNone(secret)                                            # the worker loads the background key
        self.assertNotIn("_defer_until", kw)
        self.offer([self.cand(i, i) for i in range(1, 9)])                   # the same search again: no second task
        self.assertEqual(len(self.pool.calls), 1)

    def test_an_opened_job_is_taken_ahead_of_search_checks(self):
        self.offer([self.cand(42, None)], trigger="detail")
        (_fn, _keys, _s), kw = self.pool.calls[0]
        self.assertIn("_defer_until", kw)

    def test_a_cache_hit_answers_inline_and_a_cap_pauses_with_a_state(self):
        k = store.cache_key(self.tb, "rv-search", "jh1", self.engine, config.model(), schema_version=config.prompt_version())
        store.enqueue(k, account_slug=self.tb, trigger="search", source="jobportal", source_ref="1", jp_user=self.jp_slug,
                      resume_version="rv-search", job_hash="jh1", engine_version=self.engine, model=config.model(), inputs={})
        store.claim(k)
        store.complete(k, {"final": {"verdict": "stretch"}}, 0.01)
        r = self.offer([self.cand(1, 1)])
        self.assertEqual(r.json()["results"][0]["status"], "completed")
        self.assertEqual(self.pool.calls, [])
        budget.reserve(self.tb, 0.25, "t")
        r = self.offer([self.cand(2, 1)]).json()
        self.assertEqual((r["results"][0]["status"], r["results"][0]["reason"], r["state"]),
                         ("off", "daily_cap_reached", "daily_cap_reached"))
        self.assertEqual(self.pool.calls, [])

    def test_a_locked_key_is_reported_not_queued(self):
        access.set_auto(self.tb, False)
        conn = db.get_connection()
        conn.execute("UPDATE accounts SET auto_fit_analysis = 1 WHERE slug = ?", (self.tb,))
        conn.commit()
        conn.close()
        r = self.offer([self.cand(3, 1)]).json()
        self.assertEqual((r["results"][0]["reason"], r["state"]), ("no_key", "key_locked"))
        self.assertEqual(self.pool.calls, [])

    def test_resumes_endpoint_returns_only_granted_resumes_with_preferences(self):
        from app.workspace import screening
        # sponsorship_required is a choice now, so the store canonicalises the case.
        screening.set_answer(self.me["id"], "sponsorship_required", "yes")
        other = self.make_legacy_account("otherowner", email="other@example.com")
        conn = db.get_connection()
        conn.execute("INSERT INTO resumes (slug, data_json, updated_at, owner_account_slug) VALUES ('not-mine', ?, 'x', ?)",
                     (json.dumps(RESUME), other))
        conn.execute("INSERT INTO account_resumes (account_slug, resume_slug, permission) VALUES (?, 'not-mine', 'edit')", (other,))
        conn.commit()
        conn.close()
        r = self.post("/api/workspace/fit/resumes", {"legacy_user_id": self.jp_slug})
        self.assertEqual([x["slug"] for x in r.json()["resumes"]], ["ws-resume"])
        self.assertEqual(r.json()["preferences"].get("sponsorship_required"), "Yes")
        body = json.dumps({"legacy_user_id": self.jp_slug}).encode()
        self.assertEqual(self.client.post("/api/workspace/fit/resumes", content=body).status_code, 401)

    def test_saving_a_pasted_resume_needs_an_explicit_signed_call_and_a_key(self):
        from app import resume_parser
        orig = resume_parser.parse_resume
        resume_parser.parse_resume = lambda text, key: ({"contact": {"name": "Pat Lee"}, "summary": "x", "skills": {},
                                                         "experience": [], "education": [], "certifications": []}, 0.01)
        try:
            payload = {"legacy_user_id": self.jp_slug, "resume_text": "Pat Lee. Backend engineer with Python APIs. " * 3}
            r = self.post("/api/workspace/fit/save-resume", payload)
            self.assertTrue(r.json().get("ok"), r.text)
            self.assertIn("Pat Lee", r.json()["label"])
            access.set_auto(self.tb, False)
            self.assertEqual(self.post("/api/workspace/fit/save-resume", payload).json()["error"], "key_locked")
        finally:
            resume_parser.parse_resume = orig


class Tailoring(FitCase):
    def make_run(self, rid, stems):
        from app import runs
        runs.create_run(request_id=rid, login_kind="account", account_slug=self.acct, resume_slug="r", resume_snapshot=BACKEND,
                        to_email="x@example.com", processing_mode="batch", cache_choice="auto", cache_split=True, fit_floor=0,
                        rescore=True, page_mode="auto", c2c_enabled=False, c2c_pages=None, c2c_gate_optional=False,
                        thinking_effort="medium", smart_effort=False, skip_poor_fit=False, allow_duplicates=False,
                        api_key_source="own", session_dir="/tmp/x", jobs=[{"stem": s, "jd": jd, "source": "paste"} for s, jd in stems])

    def recorded(self, rid):
        conn = db.get_connection()
        try:
            return {r["stem"]: json.loads(r["canonical_fit_json"]) for r in conn.execute(
                "SELECT stem, canonical_fit_json FROM run_jobs WHERE request_id = ? AND canonical_fit_json IS NOT NULL", (rid,))}
        finally:
            conn.close()

    def test_every_job_is_verified_before_tailoring_and_reused_after(self):
        import claude_service
        client = FakeClient([upgrade_gaps])
        orig = claude_service.build_client
        claude_service.build_client = lambda key: client
        jobs = [{"stem": "Payco Backend Engineer", "jd": JD_BACKEND}, {"stem": "Clinic Registered Nurse", "jd": JD_NURSE}]
        try:
            self.make_run("r1", [(j["stem"], j["jd"]) for j in jobs])
            keys = tailor.prepare_run("r1", self.acct, BACKEND, jobs, "sk-run")
            self.assertEqual(len(keys), 2)                                     # guidance for both
            guidance.clear(keys)
            self.assertEqual(len(client.calls), 1)                            # both jobs, one request
            self.assertEqual({f["verification"]["status"] for f in self.recorded("r1").values()}, {"verified"})
            self.make_run("r2", [(jobs[0]["stem"], jobs[0]["jd"])])
            guidance.clear(tailor.prepare_run("r2", self.acct, BACKEND, jobs[:1], "sk-run"))
            self.assertEqual(len(client.calls), 1)                            # cached: no second paid call
            self.assertEqual(self.recorded("r2")[jobs[0]["stem"]]["verification"]["status"], "verified")
        finally:
            claude_service.build_client = orig

    def test_a_provider_outage_tailors_on_the_preliminary_fit(self):
        import claude_service
        client = FakeClient([_anthropic_error("timeout"), _anthropic_error("timeout")])
        orig = claude_service.build_client
        claude_service.build_client = lambda key: client
        try:
            self.make_run("r4", [("A", JD_BACKEND)])
            guidance.clear(tailor.prepare_run("r4", self.acct, BACKEND, [{"stem": "A", "jd": JD_BACKEND}], "k"))
        finally:
            claude_service.build_client = orig
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(self.recorded("r4")["A"]["verification"]["status"], "none")

    def test_job_portal_down_leaves_the_run_untouched(self):
        self.jp.down = True
        self.make_run("r3", [("A", JD_BACKEND)])
        self.assertEqual(tailor.prepare_run("r3", self.acct, BACKEND, [{"stem": "A", "jd": JD_BACKEND}], "k"), [])


class GuidanceReachesTheTailoringCall(unittest.TestCase):
    def fit(self):
        return {"requirements": [{"id": "1"}],
                "supported": [{"id": "1", "text": "Experience with PostgreSQL", "evidence": ["Built payment APIs on PostgreSQL."]}],
                "transferable": [], "missing": [{"id": "2", "text": "Must have experience with Kafka streaming."}],
                "hard_blockers": [], "preferred_gaps": [], "ai": None}

    def test_guidance_names_evidence_and_gaps_and_never_permits_adding(self):
        text = guidance.build(self.fit())
        self.assertIn('"Experience with PostgreSQL" (evidence: "Built payment APIs', text)
        self.assertIn("Do not claim or imply direct experience", text)
        self.assertIn("It never permits adding anything", text)
        self.assertNotRegex(text, DASHES)

    def test_registered_guidance_is_appended_after_the_cached_prefix_only(self):
        import app  # noqa: F401 - applies legacy_patches
        import claude_service
        kw = {"match_score": 70, "matched_keywords": [], "missing_keywords": [], "missing_must_haves": [], "notes": "",
              "fit_verdict": "stretch", "fit_rationale": ""}
        plain = claude_service.tailor_params(RESUME, JD_BACKEND, kw, "1h", True)
        key = guidance.register(RESUME, JD_BACKEND, "GUIDANCE-BLOCK")
        try:
            guided = claude_service.tailor_params(RESUME, JD_BACKEND, kw, "1h", True)
        finally:
            guidance.clear([key])
        self.assertEqual(guided["messages"][0]["content"][0], plain["messages"][0]["content"][0])
        self.assertTrue(guided["messages"][0]["content"][-1]["text"].endswith("\nGUIDANCE-BLOCK"))
        self.assertEqual(claude_service.tailor_params(RESUME, JD_BACKEND, kw, "1h", True), plain)


class SettingsAndEstimates(FitCase):
    def test_dashboard_card_shows_the_state_and_the_usd_cap(self):
        c = self.fresh_client()
        c.post("/tailorbird/login", data={"username": "fituser", "password": "legacy-pass-1"})
        page = c.get("/tailorbird/account").text
        self.assertIn("Automatic job fit checks", page)
        self.assertIn("at most $0.25 a day", page)
        self.assertIn("Status: <strong>", page)

    def test_run_estimate_states_the_verification_ceiling_only_when_it_can_run(self):
        from app import panel
        from app.routes import _fit_checks_for
        self.assertIsNone(panel.compute(RESUME, jobs=4, **panel.defaults())["fit_check_max"])
        self.assertTrue(_fit_checks_for({"slug": self.acct}))
        p = panel.compute(RESUME, jobs=4, fit_checks=True, **panel.defaults())
        self.assertTrue(p["fit_check_max"])
        self.assertTrue(any("fit" in n.lower() for n in p["notes"]))
        os.environ["FIT_ENRICH_ON_TAILOR"] = "0"
        self.assertFalse(_fit_checks_for({"slug": self.acct}))

    def test_per_job_numbers_are_sane(self):
        self.assertGreater(enrich.estimated_cost(), 0.0005)
        self.assertLess(enrich.estimated_cost(), 0.02)
        self.assertGreaterEqual(enrich.max_cost_per_job(), enrich.estimated_cost())


class WorkspacePages(FitCase, WorkspaceCase):
    flags_env = "unified_identity=on,workspace_navigation=on,application_queue=on,screening_profile=on,fit_intelligence=on"

    def setUp(self):
        super().setUp()
        self.me = self.make_workspace_user()
        self.sign_in(self.client, "ws@example.com", next_="/workspace")

    def test_the_confirm_page_shows_the_cost_before_confirming(self):
        from tests.base import JOB
        iid = self.stage(self.me, {**JOB, "description": JD_BACKEND * 2})
        page = self.client.get(f"/workspace/intake/{iid}").text
        for t in ("Estimated cost", "Tailoring 1 job: about", "Verifying fit first", "These are estimates"):
            self.assertIn(t, page)

    def test_the_recorded_fit_is_shown_escaped_and_labelled(self):
        from app import runs
        a = self.create_app(self.me)["application"]
        runs.create_run(request_id="reqws1", login_kind="account", account_slug=None, resume_slug="ws-resume", resume_snapshot=RESUME,
                        to_email="x@example.com", processing_mode="batch", cache_choice="auto", cache_split=True, fit_floor=0,
                        rescore=True, page_mode="auto", c2c_enabled=False, c2c_pages=None, c2c_gate_optional=False,
                        thinking_effort="medium", smart_effort=False, skip_poor_fit=False, allow_duplicates=True,
                        api_key_source="own", session_dir="/tmp/x", jobs=[{"stem": "Acme Eng", "jd": JD_BACKEND, "source": "paste"}])
        fit = {"verification": {"status": "verified"}, "supported": [], "missing": [],
               "final": {"verdict": "stretch", "reason": "Close on payments.", "confidence": "medium", "source": "verified",
                         "strengths": [{"text": "Payments <b>APIs</b>"}], "gaps": [{"text": "Kafka not shown in the resume"}],
                         "conflicts": []}}
        runs.record_canonical_fit("reqws1", "Acme Eng", fit, True)
        conn = db.get_connection()
        conn.execute("UPDATE application SET run_request_id = 'reqws1', run_job_stem = 'Acme Eng' WHERE id = ?", (a["id"],))
        conn.commit()
        conn.close()
        page = self.client.get(f"/workspace/applications/{a['id']}").text
        for t in ("Fit for this job", "Verified", "Close on payments.", "Kafka not shown in the resume", "Payments &lt;b&gt;APIs&lt;/b&gt;"):
            self.assertIn(t, page)
        self.assertNotIn("Payments <b>APIs", page)

    def test_no_recorded_fit_no_section(self):
        a = self.create_app(self.me)["application"]
        self.assertNotIn("Fit for this job", self.client.get(f"/workspace/applications/{a['id']}").text)


class FitFloorRejection(WorkspaceCase):
    flags_env = "unified_identity=on,workspace_navigation=on,application_queue=on"

    def test_a_fit_floor_rejection_is_not_reported_as_a_retryable_failure(self):
        from app import runs
        from app.workspace import applications as apps, tailoring
        me = self.make_workspace_user()
        a = self.create_app(me)["application"]
        runs.create_run(request_id="reqfloor", login_kind="account", account_slug=None, resume_slug="ws-resume", resume_snapshot=RESUME,
                        to_email="x@example.com", processing_mode="batch", cache_choice="auto", cache_split=True, fit_floor=60,
                        rescore=True, page_mode="auto", c2c_enabled=False, c2c_pages=None, c2c_gate_optional=False,
                        thinking_effort="medium", smart_effort=False, skip_poor_fit=False, allow_duplicates=True,
                        api_key_source="own", session_dir="/tmp/x", jobs=[{"stem": "Acme Eng", "jd": JD_BACKEND, "source": "paste"}])
        runs.update_job_outcome("reqfloor", "Acme Eng", "failed", "Acme", "Eng", failure_reason="job fit 18 is below the 60 floor. Rationale.")
        runs.update_status("reqfloor", status="done")
        conn = db.get_connection()
        tailoring._op(conn, a["id"], f"tailor:{a['id']}:1", 1)
        conn.commit()
        conn.close()
        a = apps.transition(a["id"], "tailoring_queued", expected_version=a["version"], run_request_id="reqfloor", run_job_stem="Acme Eng")
        a = tailoring.reconcile(a)
        self.assertEqual((a["state"], a["last_error_code"]), ("tailoring_failed", "below_fit_floor"))
        self.assertFalse(tailoring.can_retry(a)[0])


class TheTailoringGate(FitCase):
    """Engine v2 decides what is worth tailoring; the vendored Haiku floor no longer does."""

    def fit(self, verdict, conflicts=(), verified=True):
        return {"final": {"verdict": verdict, "score": 50, "conflicts": list(conflicts)},
                "verification": {"status": "verified" if verified else "none"}}

    def record(self, request_id, stem, fit):
        from app import runs
        runs.create_run(request_id=request_id, login_kind="account", account_slug=self.acct, resume_slug="r",
                        resume_snapshot=BACKEND, to_email="x@example.com", processing_mode="batch", cache_choice="auto",
                        cache_split=True, fit_floor=60, rescore=False, page_mode="auto", c2c_enabled=False,
                        c2c_pages=None, c2c_gate_optional=False, thinking_effort="medium", smart_effort=False,
                        skip_poor_fit=False, allow_duplicates=True, api_key_source="own", session_dir="/tmp/g",
                        jobs=[{"stem": stem, "jd": JD_BACKEND, "source": "paste"}])
        runs.record_canonical_fit(request_id, stem, fit, False)

    def test_only_a_confirmed_blocker_stops_a_job(self):
        from app.intelligence import gate
        hard = [{"text": "Active RN license required", "verified": True}]
        soft = [{"text": "7+ years of experience", "verified": True, "soft": True}]
        cases = {
            "g1": (self.fit("not_fit", hard), True),                  # confirmed blocker: skipped
            "g2": (self.fit("not_fit", []), False),                   # not_fit with nothing confirmed: still tailored
            "g3": (self.fit("not_fit", soft), False),                 # a shortfall is not a blocker
            "g4": (self.fit("stretch", []), False),
            "g5": (self.fit("good_fit", []), False),
            "g6": (self.fit("not_fit", [{"text": "x", "verified": True, "refuted": True}]), False),
        }
        for rid, (fit, should_skip) in cases.items():
            with self.subTest(rid=rid):
                self.record(rid, "A Job", fit)
                skipped = gate.decide(rid, ["A Job"])
                self.assertEqual(bool(skipped), should_skip, skipped)
                if should_skip:
                    self.assertIn("Active RN license", skipped["A Job"])
                    self.assertIn("never billed", skipped["A Job"])

    def test_a_job_with_no_recorded_fit_is_never_rejected(self):
        from app.intelligence import gate
        from app import runs
        runs.create_run(request_id="g7", login_kind="account", account_slug=self.acct, resume_slug="r",
                        resume_snapshot=BACKEND, to_email="x@example.com", processing_mode="batch", cache_choice="auto",
                        cache_split=True, fit_floor=60, rescore=False, page_mode="auto", c2c_enabled=False,
                        c2c_pages=None, c2c_gate_optional=False, thinking_effort="medium", smart_effort=False,
                        skip_poor_fit=False, allow_duplicates=True, api_key_source="own", session_dir="/tmp/g",
                        jobs=[{"stem": "No Fit Job", "jd": JD_BACKEND, "source": "paste"}])
        self.assertEqual(gate.decide("g7", ["No Fit Job"]), {})       # Job Portal down: tailor it anyway

    def test_the_gate_is_on_with_the_flag_and_can_be_put_back(self):
        from app.intelligence import gate
        self.assertEqual(gate.mode(), "v2")
        self.assertTrue(gate.in_charge(self.acct))
        os.environ["FIT_TAILOR_GATE"] = "legacy"
        self.assertFalse(gate.in_charge(self.acct))
        os.environ.pop("FIT_TAILOR_GATE")
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        self.assertFalse(gate.in_charge(self.acct))                   # no canonical fit to decide with

    def test_the_run_hands_the_vendored_floor_zero_when_v2_decides(self):
        import inspect
        from app import worker
        src = inspect.getsource(worker.run_batch)
        self.assertIn("tailor_floor = 0", src)
        self.assertIn("floor=tailor_floor", src)
        self.assertNotIn('floor=run["fit_floor"]', src)

    def test_a_location_conflict_settled_by_the_relocation_answer_never_blocks(self):
        # Varick Agents, 2026-10-03: "Based in SF or willing to relocate" confirmed as a conflict by the AI
        # review for a Sunnyvale candidate whose relocation answer is yes. It must be tailored.
        from app.intelligence import gate
        text = "Based in SF or willing to relocate. On-site in our Financial District office."
        req = {"id": "19", "text": text, "category": "location", "evidence": ["city: Sunnyvale", "relocation: Yes"],
               "alternatives": ["Based in SF", "willing to relocate"]}
        fit = self.fit("not_fit", [{"type": "location", "requirement_id": "19", "text": text, "verified": True}])
        fit["requirements"] = [req]
        self.assertIsNone(gate._reason(fit))
        self.assertTrue(gate.summary(fit)["tailors"])
        # the same conflict without a yes to relocation, or with a job that does not offer relocation, still blocks
        fit["requirements"] = [dict(req, evidence=["city: Sunnyvale", "relocation: No"])]
        self.assertIsNotNone(gate._reason(fit))
        # 2026-10-06, Kaizen Labs: no "relocate" in the line, but moving to New York meets it
        ny = "This is a hybrid role based out of our New York City HQ. Candidates must reside in New York or be able to commute to New York City."
        fit3 = self.fit("not_fit", [{"type": "location", "requirement_id": "19", "text": ny, "verified": True}])
        fit3["requirements"] = [dict(req, text=ny, alternatives=[])]
        self.assertIsNone(gate._reason(fit3))
        locals_ = "Local candidates only: you must currently reside in Phoenix, AZ."
        fit4 = self.fit("not_fit", [{"type": "location", "requirement_id": "19", "text": locals_, "verified": True}])
        fit4["requirements"] = [dict(req, text=locals_, alternatives=[])]
        self.assertIsNotNone(gate._reason(fit4))
        # the evidence may list only city and country: the saved relocation answer settles it
        fit5 = self.fit("not_fit", [{"type": "location", "requirement_id": "19", "text": ny, "verified": True}])
        fit5["requirements"] = [dict(req, text=ny, alternatives=[], evidence=["city: Sunnyvale", "country: US"])]
        self.assertIsNotNone(gate._reason(fit5))                       # unknown answer: the verdict stands
        self.assertIsNone(gate._reason(fit5, relocates=True))
        self.assertIsNotNone(gate._reason(fit5, relocates=False))
        fixed = "Must live in London, United Kingdom."
        fit2 = self.fit("not_fit", [{"type": "location", "requirement_id": "19", "text": fixed, "verified": True}])
        fit2["requirements"] = [dict(req, text=fixed, alternatives=[])]
        self.assertIsNotNone(gate._reason(fit2))

    def test_the_confirm_page_says_which_jobs_will_be_skipped(self):
        from app.intelligence import gate
        hard = [{"text": "Must hold an active RN license", "verified": True}]
        s = gate.summary(self.fit("not_fit", hard))
        self.assertFalse(s["tailors"])
        self.assertTrue(s["checked"])
        self.assertIn("RN license", s["reason"])
        self.assertTrue(gate.summary(self.fit("stretch"))["tailors"])
        self.assertTrue(gate.summary(None)["tailors"])


if __name__ == "__main__":
    unittest.main()

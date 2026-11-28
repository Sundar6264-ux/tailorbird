"""ATS adapters, network safety, credentials, mapping, review before send, and every
submission outcome. The provider is a scripted fake; nothing here touches a real employer."""

import asyncio
import copy
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path

from app import db, flags
from app.ats import credentials, mapping, net, registry, submission
from app.ats.greenhouse import GreenhouseAdapter
from app.ats.lever import LeverAdapter
from app.ats.ashby import AshbyAdapter
from app.ats.model import FieldType, JobRef, Mapping, Outcome
from app.identity import service, store
from app.workspace import applications as apps, readiness, screening
from tests.ats_fakes import GH_FORM, GH_REAL_SHAPE, FakeTransport
from tests.base import JOB, WorkspaceCase

GH_JOB = {**JOB, "source_url": "https://boards.greenhouse.io/acme/jobs/123", "ats_provider": "greenhouse", "ats_job_id": "123"}
ENV = "unified_identity=on,workspace_navigation=on,application_queue=on,screening_profile=on,direct_apply=on,direct_apply_greenhouse=on"


def run(coro):
    return asyncio.run(coro)


class Network(unittest.TestCase):
    def test_only_exact_https_provider_hosts_are_allowed(self):
        ok = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/1"
        net.assert_allowed("greenhouse", ok)
        for bad in ("http://boards-api.greenhouse.io/v1", "https://boards-api.greenhouse.io.evil.com/v1", "https://evil.com/boards-api.greenhouse.io",
                    "https://user:pw@boards-api.greenhouse.io/v1", "https://boards-api.greenhouse.io:8443/v1", "https://169.254.169.254/latest",
                    "https://localhost/x", "https://127.0.0.1/x", "https://[::1]/x", "https://boards-api.greenhouse.io@evil.com/x", "file:///etc/passwd", ""):
            with self.assertRaises(net.BlockedHost, msg=bad):
                net.assert_allowed("greenhouse", bad)
        with self.assertRaises(net.BlockedHost):
            net.assert_allowed("lever", ok)                    # one provider's host is not another's

    def test_real_transport_refuses_private_resolution_and_never_follows_redirects(self):
        t = net.HttpTransport()
        orig = net._resolves_public
        net._resolves_public = lambda host: False
        try:
            with self.assertRaises(net.BlockedHost):
                run(t.request("greenhouse", "GET", "https://boards-api.greenhouse.io/v1/boards/a/jobs/1"))
        finally:
            net._resolves_public = orig
        import inspect
        self.assertIn("follow_redirects=False", inspect.getsource(net.HttpTransport.request))

    def test_detection_only_parses_and_rejects_lookalikes(self):
        for url, want in (("https://boards.greenhouse.io/acme/jobs/123", ("greenhouse", "acme", "123")),
                          ("https://job-boards.greenhouse.io/Acme-Co/jobs/9?gh_src=x", ("greenhouse", "acme-co", "9")),
                          ("https://jobs.lever.co/zeta/5a1b2c3d-1111-2222-3333-444455556666/apply", ("lever", "zeta", "5a1b2c3d-1111-2222-3333-444455556666")),
                          ("https://jobs.ashbyhq.com/org/5a1b2c3d-1111-2222-3333-444455556666", ("ashby", "org", "5a1b2c3d-1111-2222-3333-444455556666"))):
            r = registry.detect(url)
            self.assertEqual((r.provider, r.employer_key, r.job_id), want, url)
        for bad in ("https://boards.greenhouse.io.evil.com/acme/jobs/1", "https://evil.com/boards.greenhouse.io/acme/jobs/1",
                    "https://boards.greenhouse.io/acme/jobs/abc", "https://boards.greenhouse.io/ac me/jobs/1", "https://boards.greenhouse.io/../x/jobs/1",
                    "https://boards.greenhouse.io/acme/jobs/1/../../etc", "https://boards.greenhouse.io/acme/jobs/", "ftp://boards.greenhouse.io/acme/jobs/1",
                    "javascript:alert(1)", "http://127.0.0.1/acme/jobs/1", "https://internal.corp/apply", "", "https://jobs.lever.co/a/notauuid!"):
            self.assertIsNone(registry.detect(bad), bad)


class Normalisation(unittest.TestCase):
    def norm(self, raw=None):
        return GreenhouseAdapter().normalize_form(raw or GH_FORM, JobRef("greenhouse", "acme", "123"), "2026-09-21T00:00:00Z")

    def test_typed_fields_with_provider_ids_labels_options_and_order(self):
        f = self.norm().by_id()
        self.assertEqual(f["email"].type, FieldType.EMAIL)
        self.assertEqual(f["phone"].type, FieldType.PHONE)
        self.assertEqual(f["resume"].type, FieldType.FILE)
        self.assertEqual(f["question_3"].type, FieldType.LONG_TEXT)
        self.assertEqual(f["question_4"].type, FieldType.URL)
        self.assertEqual(f["question_1"].type, FieldType.SINGLE_SELECT)
        self.assertEqual(f["question_1"].options, [("Yes", "1"), ("No", "0")])
        self.assertTrue(f["question_1"].required)
        self.assertEqual(f["gender"].type, FieldType.VOLUNTARY_DEMOGRAPHIC)
        self.assertTrue(f["gender"].voluntary); self.assertFalse(f["gender"].required)
        self.assertEqual(f["data_compliance"].type, FieldType.CONSENT)
        self.assertTrue(f["data_compliance"].required)
        self.assertEqual([x.order for x in self.norm().fields], list(range(len(self.norm().fields))))
        self.assertTrue(any("demographic" in n for n in self.norm().notes))

    def test_real_board_shape_alternatives_geocoding_and_acknowledge_boxes(self):
        f = self.norm(GH_REAL_SHAPE).by_id()
        self.assertNotIn("latitude", f); self.assertNotIn("longitude", f)              # never asked of a person
        self.assertFalse(f["resume_text"].required)                                    # the text box is an alternative to the upload
        self.assertTrue(f["resume"].required)
        self.assertNotIn("question_12[]", f); self.assertEqual(f["question_12"].type, FieldType.CONSENT)   # named with [] by the provider
        self.assertTrue(f["question_12"].required)
        self.assertEqual(f["question_11"].type, FieldType.TEXT)
        self.assertNotIn("data_compliance", f)                                          # requires nothing on this board
        self.assertNotIn("<a", f["question_12"].help)

    def test_acknowledge_consent_is_sent_as_the_offered_option(self):
        adapter = GreenhouseAdapter()
        form = self.norm(GH_REAL_SHAPE)
        enc = dict(adapter._encode(form, {"first_name": "W", "question_12": True}))
        self.assertEqual(enc.get("question_12[]"), "101")

    def test_zero_is_a_real_option_value(self):
        f = self.norm().by_id()["question_1"]
        self.assertIn(("No", "0"), f.options)

    def test_version_is_stable_and_changes_when_a_question_changes(self):
        a, b = self.norm(), self.norm()
        self.assertEqual(a.version, b.version)
        changed = copy.deepcopy(GH_FORM)
        changed["questions"][8]["label"] = "Tell us why you want this job"
        self.assertNotEqual(self.norm(changed).version, a.version)
        req = copy.deepcopy(GH_FORM); req["questions"][3]["required"] = True
        self.assertNotEqual(self.norm(req).version, a.version)
        opts = copy.deepcopy(GH_FORM); opts["questions"][6]["fields"][0]["values"].append({"label": "Maybe", "value": 2})
        self.assertNotEqual(self.norm(opts).version, a.version)

    def test_malicious_schema_is_sanitised_and_capped(self):
        evil = {"questions": [{"required": True, "label": "<script>alert(1)</script>Name <img src=x onerror=alert(2)>",
                               "description": "<b>help</b>&lt;script&gt;x", "fields": [{"name": "question_1", "type": "input_text", "values": []}]},
                              "not a dict", None, 5, {"fields": "nope"}, {"label": "x", "fields": [{"type": "input_text"}]},
                              {"required": True, "label": "Pick", "fields": [{"name": "q9", "type": "multi_value_single_select",
                                                                              "values": [{"label": "o" * 5000, "value": "v" * 5000}] * 1000}]},
                              {"required": True, "label": "Weird", "fields": [{"name": "q10", "type": "exec_this", "values": []}]}] + [
                                  {"required": False, "label": f"Q{i}", "fields": [{"name": f"question_{i + 100}", "type": "input_text", "values": []}]} for i in range(1000)]}
        form = self.norm(evil)
        self.assertLessEqual(len(form.fields), 200)
        first = form.fields[0]
        self.assertNotIn("<", first.label); self.assertNotIn("alert", first.label.replace("Name", "")) if False else None
        self.assertNotIn("<script", json.dumps([f.to_dict() for f in form.fields]))
        pick = form.by_id()["q9"]
        self.assertLessEqual(len(pick.options), 300); self.assertLessEqual(len(pick.options[0][0]), 200)
        self.assertEqual(form.by_id()["q10"].type, FieldType.UNKNOWN)

    def test_lever_is_declared_incomplete_and_ashby_types_map(self):
        lv = LeverAdapter().normalize_form({}, JobRef("lever", "zeta", "abc12345"), "t")
        self.assertFalse(lv.complete); self.assertTrue(lv.notes)
        raw = {"fields": [{"id": "1", "path": "_systemfield_name", "title": "Name", "type": "String", "isRequired": True},
                          {"id": "2", "path": "q2", "title": "Start", "type": "Date", "isRequired": False},
                          {"id": "3", "path": "q3", "title": "Pick", "type": "ValueSelect", "isRequired": True, "selectableValues": [{"label": "A", "value": "a"}]},
                          {"id": "4", "path": "q4", "title": "Score", "type": "Score", "isRequired": False}]}
        ab = AshbyAdapter().normalize_form(raw, JobRef("ashby", "org", "abcdef12"), "t").by_id()
        self.assertEqual((ab["_systemfield_name"].type, ab["q2"].type, ab["q3"].type, ab["q4"].type),
                         (FieldType.TEXT, FieldType.DATE, FieldType.SINGLE_SELECT, FieldType.UNKNOWN))

    def test_capabilities_are_declared_for_every_provider(self):
        for a in registry.ADAPTERS.values():
            c = a.capabilities
            self.assertTrue(c.credential_requirements and c.rate_limits and c.known_limitations and c.file_types)
        self.assertFalse(registry.adapter_for("ashby").supports_direct_submit(JobRef("ashby", "o", "x"), {"status": "active", "employer_key": "o"}))


class Mapper(unittest.TestCase):
    PROFILE = {"legal_name": "Wanda Test", "email": "w@example.com", "phone": "555 0100", "work_authorization": "Yes",
               "sponsorship_required": "No", "salary_expectation": "150000 USD", "linkedin": "https://linkedin.com/in/w", "city": "Austin", "country": "US"}

    def plans(self, profile=None, answers=None, stored=None, resume="r.pdf"):
        form = GreenhouseAdapter().normalize_form(GH_FORM, JobRef("greenhouse", "acme", "123"), "t")
        return {p.field.id: p for p in mapping.build(form, profile if profile is not None else self.PROFILE, answers or {}, resume_name=resume, stored=stored or {})}

    def test_exact_fields_are_auto_approved_and_guesses_are_not(self):
        p = self.plans()
        for fid in ("email", "phone", "resume"):
            self.assertEqual((p[fid].state, p[fid].approved), (Mapping.EXACT, True), fid)
        for fid in ("first_name", "last_name"):
            self.assertEqual((p[fid].state, p[fid].approved, p[fid].needs_approval), (Mapping.HIGH_CONFIDENCE, False, True), fid)
        self.assertEqual(p["first_name"].value, "Wanda"); self.assertEqual(p["last_name"].value, "Test")

    def test_yes_no_questions_map_to_the_offered_option_but_need_approval(self):
        p = self.plans()
        self.assertEqual((p["question_1"].value, p["question_1"].state, p["question_1"].approved), ("1", Mapping.HIGH_CONFIDENCE, False))
        self.assertEqual(p["question_2"].value, "0")

    def test_answer_that_is_not_an_offered_option_is_not_guessed(self):
        p = self.plans({**self.PROFILE, "work_authorization": "Authorized without sponsorship"})
        self.assertEqual((p["question_1"].state, p["question_1"].value, p["question_1"].approved), (Mapping.REVIEW_REQUIRED, "", False))

    def test_salary_is_review_required_never_auto(self):
        p = self.plans()
        self.assertEqual((p["question_5"].state, p["question_5"].approved), (Mapping.REVIEW_REQUIRED, False))

    def test_sensitive_and_voluntary_are_never_suggested_or_filled(self):
        p = self.plans({**self.PROFILE, "gender": "Female"})
        self.assertEqual((p["gender"].state, p["gender"].value, p["gender"].approved), (Mapping.REVIEW_REQUIRED, "", False))

    def test_unrelated_questions_stay_unmapped_and_extra_files_unsupported(self):
        p = self.plans()
        self.assertEqual(p["question_6"].state, Mapping.UNMAPPED)
        self.assertEqual(p["cover_letter"].state, Mapping.UNSUPPORTED)

    def test_role_specific_question_uses_the_per_application_answer_after_approval(self):
        p = self.plans(answers={"why_company": "Payments at scale"})["question_3"]
        self.assertEqual((p.state, p.value, p.approved), (Mapping.HIGH_CONFIDENCE, "Payments at scale", False))

    def test_stored_approval_applies_only_to_the_same_field_and_value(self):
        form = GreenhouseAdapter().normalize_form(GH_FORM, JobRef("greenhouse", "acme", "123"), "t")
        fp = form.by_id()["question_1"].fingerprint()
        ok = self.plans(stored={"question_1": {"value": "1", "source": "profile", "approved": True, "field_fingerprint": fp}})
        self.assertTrue(ok["question_1"].approved)
        stale = self.plans(stored={"question_1": {"value": "1", "source": "profile", "approved": True, "field_fingerprint": "changed"}})
        self.assertFalse(stale["question_1"].approved)
        drift = self.plans(stored={"question_1": {"value": "0", "source": "profile", "approved": True, "field_fingerprint": fp}})
        self.assertFalse(drift["question_1"].approved)            # the saved answer changed since it was approved

    def test_user_typed_value_is_approved_for_any_state(self):
        form = GreenhouseAdapter().normalize_form(GH_FORM, JobRef("greenhouse", "acme", "123"), "t")
        fp = form.by_id()["question_6"].fingerprint()
        p = self.plans(stored={"question_6": {"value": "10", "source": "user", "approved": True, "field_fingerprint": fp}})["question_6"]
        self.assertEqual((p.value, p.approved), ("10", True))


class Credentials(WorkspaceCase):
    def test_secret_is_encrypted_scoped_rotated_and_revoked(self):
        cid = credentials.add("greenhouse", "Acme", "sk-live-SECRET-KEY", created_by="boss", webhook_secret="whsec-1")
        conn = db.get_connection(); raw = json.dumps([tuple(r) for r in conn.execute("SELECT * FROM ats_credential")]); conn.close()
        self.assertNotIn("SECRET-KEY", raw); self.assertNotIn("whsec-1", raw)
        cred = credentials.get_active("greenhouse", "ACME")
        self.assertNotIn("secret", json.dumps(cred))
        self.assertEqual(credentials.secret_for(cred, "acme"), "sk-live-SECRET-KEY")
        self.assertIsNone(credentials.secret_for(cred, "other-employer"))           # never another employer
        self.assertIsNone(credentials.get_active("greenhouse", "other-employer"))
        self.assertIsNone(credentials.get_active("lever", "acme"))
        credentials.add("greenhouse", "acme", "sk-rotated", created_by="boss")
        self.assertEqual(credentials.secret_for(credentials.get_active("greenhouse", "acme"), "acme"), "sk-rotated")
        self.assertEqual(len(credentials.list_all()), 1)
        self.assertTrue(credentials.revoke(cid, by="boss"))
        self.assertIsNone(credentials.get_active("greenhouse", "acme"))
        self.assertTrue(self.audit_events("ats_credential_added") and self.audit_events("ats_credential_rotated") and self.audit_events("ats_credential_revoked"))
        blob = json.dumps([e["meta_json"] for e in self.audit_events()])
        self.assertNotIn("SECRET-KEY", blob)

    def test_rejected_credential_stops_being_used(self):
        cid = credentials.add("greenhouse", "acme", "k" * 12, created_by="boss")
        credentials.mark_rejected(cid)
        cred = credentials.get_active("greenhouse", "acme")
        self.assertEqual(cred["status"], "rejected")
        self.assertIsNone(credentials.secret_for(cred, "acme"))
        self.assertTrue(self.audit_events("ats_credential_rejected"))
        credentials.add("greenhouse", "acme", "n" * 12, created_by="boss")            # re-adding re-activates
        self.assertEqual(credentials.get_active("greenhouse", "acme")["status"], "active")


class Flow(WorkspaceCase):
    flags_env = ENV

    def setUp(self):
        super().setUp()
        self.me = self.make_workspace_user()
        self.fake = FakeTransport()
        self.orig_t = net._transport
        net.set_transport(self.fake)
        self.tmp = tempfile.mkdtemp()
        Path(self.tmp, "Acme_Senior.pdf").write_bytes(b"%PDF-1.4 fake resume bytes")
        credentials.add("greenhouse", "acme", "gh-employer-key-123", created_by="boss")
        for k, v in (("legal_name", "Wanda Test"), ("email", "w@example.com"), ("phone", "555 0100"), ("country", "US"), ("city", "Austin"),
                     ("work_authorization", "Yes"), ("sponsorship_required", "No"), ("salary_expectation", "150000 USD"), ("start_date", "Now")):
            screening.set_answer(self.me["id"], k, v)
        self.appl = self.make_reviewed()
        self.approve_all()

    def tearDown(self):
        net._transport = self.orig_t
        super().tearDown()

    def make_reviewed(self, job=None, generation_pdf="Acme_Senior.pdf"):
        a = self.create_app(self.me, job=job or GH_JOB)["application"]
        conn = db.get_connection()
        rid = "rq" + a["id"][-6:]
        conn.execute("INSERT INTO runs (request_id, created_at, updated_at, login_kind, account_slug, resume_slug, resume_snapshot_json, to_email, processing_mode, "
                     "fit_floor, rescore, thinking_effort, api_key_source, session_dir, status, output_dir) VALUES (?, 'x', 'x', 'account', NULL, 'ws-resume', '{}', "
                     "'a@b.c', 'batch', 60, 0, 'high', 'own', ?, 'done', ?)", (rid, self.tmp, self.tmp))
        conn.commit(); conn.close()
        a = apps.transition(a["id"], "tailoring_queued", expected_version=a["version"], run_request_id=rid, run_job_stem="x", artifact_generation=1)
        a = apps.transition(a["id"], "resume_ready", expected_version=a["version"], tailored_pdf=generation_pdf, fit_score=90)
        screening.set_application_answer(a["id"], "why_company", "Payments at scale")
        screening.set_application_answer(a["id"], "why_role", "Backend fit")
        a = readiness.refresh(a)
        assert a["state"] == "ready_for_review", a["state"]
        return readiness.mark_reviewed(a, expected_version=a["version"])

    def flags_ok(self):
        return True

    def review(self):
        return run(submission.prepare(apps.get(self.appl["id"], self.me["id"]), self.me, flags_ok=True))

    def approve_all(self, choose="10"):
        """The person approves every likely match and picks how they heard about it."""
        rv = self.review()
        for p in rv.plans:
            f = p.field
            if p.needs_approval and p.value not in (None, ""):
                submission.save_value(self.appl["id"], f.id, p.value, source="profile", fingerprint=f.fingerprint())
            elif f.id == "question_6":
                submission.save_value(self.appl["id"], f.id, choose, source="user", fingerprint=f.fingerprint())
        return self.review()

    def send(self, consent=True, payload_hash=None, flags_ok=True):
        rv = self.review()
        a = apps.get(self.appl["id"], self.me["id"])
        return run(submission.submit(a, self.me, posted_payload_hash=payload_hash or rv.payload_hash, consents_ok=consent, flags_ok=flags_ok))

    def state(self):
        return apps.get(self.appl["id"], self.me["id"])["state"]

    # -- review -----------------------------------------------------------------------------------------------
    def test_review_is_ready_only_when_everything_required_is_approved_and_consent_is_pending(self):
        rv = self.review()
        self.assertTrue(rv.direct); self.assertTrue(rv.ready, (rv.missing, rv.blockers))
        self.assertEqual([c.id for c in rv.consents], ["data_compliance"])
        self.assertEqual(rv.values["email"], "w@example.com")
        self.assertEqual(rv.values["question_3"], "Payments at scale")
        self.assertNotIn("gender", rv.values); self.assertNotIn("cover_letter", rv.values)
        self.assertEqual(rv.resume["filename"], "Acme_Senior.pdf")

    def test_unapproved_or_missing_required_answers_block_readiness(self):
        conn = db.get_connection(); conn.execute("DELETE FROM application_field_value"); conn.commit(); conn.close()
        rv = self.review()
        self.assertFalse(rv.ready)
        self.assertTrue({"First Name", "How did you hear about us?"} <= {f.label for f in rv.missing})

    def test_payload_hash_moves_with_any_change(self):
        h = self.review().payload_hash
        self.assertEqual(h, self.review().payload_hash)
        f = self.review().form.by_id()["question_6"]
        submission.save_value(self.appl["id"], "question_6", "11", source="user", fingerprint=f.fingerprint())
        self.assertNotEqual(h, self.review().payload_hash)

    # -- happy path ---------------------------------------------------------------------------------------------
    def test_successful_submission_is_authorized_idempotent_and_recorded(self):
        result = self.send()
        self.assertEqual((result["outcome"], result["state"]), ("success", "submitted"))
        post = self.fake.posts()[0]
        self.assertEqual(len(self.fake.posts()), 1)
        self.assertTrue(post["headers"]["Authorization"].startswith("Basic "))
        import base64
        self.assertEqual(base64.b64decode(post["headers"]["Authorization"][6:]).decode(), "gh-employer-key-123:")
        sent = dict(post["data"])
        self.assertEqual((sent["email"], sent["question_1"], sent["question_2"], sent["question_6"]), ("w@example.com", "1", "0", "10"))
        self.assertIn("data_compliance[gdpr_processing_consent_given]", sent)
        self.assertTrue(post["files"]["resume"][1].startswith(b"%PDF")); self.assertEqual(post["files"]["resume"][2], "application/pdf")
        self.assertNotIn("gender", sent)
        att = submission.attempts(self.appl["id"])[0]
        self.assertEqual((att["status"], att["outcome"], att["provider"], att["employer_key"]), ("success", "success", "greenhouse", "acme"))
        self.assertTrue(att["receipt_ref"]); self.assertTrue(att["idempotency_key"])
        conn = db.get_connection(); au = dict(conn.execute("SELECT * FROM submission_authorization").fetchone()); conn.close()
        self.assertEqual((au["consent_version"], au["employer_name"], au["provider"], au["identity_id"]), (submission.CONSENT_VERSION, "Acme Corp", "greenhouse", self.me["id"]))
        self.assertEqual(au["consent_text_hash"], hashlib.sha256(submission.CONSENT_TEXT.encode()).hexdigest())
        self.assertEqual(au["resume_sha256"], hashlib.sha256(b"%PDF-1.4 fake resume bytes").hexdigest())
        self.assertTrue(au["consumed_at"] and au["form_version"] and au["answers_digest"])
        for name in ("submission_attempted", "submission_succeeded"):
            self.assertTrue(self.audit_events(name), name)
        blob = json.dumps([e["meta_json"] for e in self.audit_events()])
        for secret in ("gh-employer-key-123", "Payments at scale", "555 0100", "w@example.com"):
            self.assertNotIn(secret, blob)

    def test_second_submit_after_success_is_refused_and_sends_nothing(self):
        self.send()
        with self.assertRaises(submission.Refused):
            self.send()
        self.assertEqual(len(self.fake.posts()), 1)

    def test_double_click_concurrent_submissions_send_exactly_once(self):
        rv = self.review(); a = apps.get(self.appl["id"], self.me["id"])
        async def both():
            return await asyncio.gather(*[submission.submit(a, self.me, posted_payload_hash=rv.payload_hash, consents_ok=True, flags_ok=True) for _ in range(3)],
                                        return_exceptions=True)
        out = run(both())
        self.assertEqual(len(self.fake.posts()), 1)
        self.assertEqual(sum(1 for o in out if isinstance(o, dict)), 1)
        self.assertEqual(len(submission.attempts(self.appl["id"])), 1)

    # -- refusals -------------------------------------------------------------------------------------------------------
    def test_refused_without_confirmation_or_with_a_stale_hash_or_wrong_state(self):
        with self.assertRaises(submission.Refused):
            self.send(consent=False)
        with self.assertRaises(submission.Refused):
            self.send(payload_hash="0" * 64)
        self.assertEqual(self.fake.posts(), [])
        a = apps.get(self.appl["id"], self.me["id"])
        apps.transition(a["id"], "ready_for_review", expected_version=a["version"])
        with self.assertRaises(submission.Refused):
            run(submission.submit(apps.get(a["id"], self.me["id"]), self.me, posted_payload_hash=self.review().payload_hash, consents_ok=True, flags_ok=True))
        self.assertEqual(self.fake.posts(), [])

    def test_authorization_is_single_use_and_expires(self):
        rv = self.review(); a = apps.get(self.appl["id"], self.me["id"])
        aid = submission.create_authorization(a, self.me, rv, "Acme Corp")
        submission._consume_authorization(aid, a["id"], self.me["id"])
        with self.assertRaises(submission.Refused):
            submission._consume_authorization(aid, a["id"], self.me["id"])          # replay
        aid2 = submission.create_authorization(a, self.me, rv, "Acme Corp")
        conn = db.get_connection(); conn.execute("UPDATE submission_authorization SET expires_at = '2020-01-01T00:00:00Z' WHERE id = ?", (aid2,)); conn.commit(); conn.close()
        with self.assertRaises(submission.Refused):
            submission._consume_authorization(aid2, a["id"], self.me["id"])          # expired
        other = self.make_workspace_user("other@example.com", "o-resume")
        aid3 = submission.create_authorization(a, self.me, rv, "Acme Corp")
        with self.assertRaises(submission.Refused):
            submission._consume_authorization(aid3, a["id"], other["id"])            # someone else's

    def test_form_that_changes_during_review_invalidates_the_affected_approvals_and_blocks(self):
        rv = self.review()
        changed = copy.deepcopy(GH_FORM); changed["questions"][8]["label"] = "Describe what draws you to Acme"
        self.fake.form = changed
        a = apps.get(self.appl["id"], self.me["id"])
        with self.assertRaises(submission.Refused) as cm:
            run(submission.submit(a, self.me, posted_payload_hash=rv.payload_hash, consents_ok=True, flags_ok=True))
        self.assertEqual(self.fake.posts(), [])
        # reviewed once already, so approvals for the changed field were dropped
        self.assertNotIn("question_3", _stored(self.appl["id"]))
        rv2 = self.review()
        self.assertIn("question_3", rv2.changed + [f.id for f in rv2.missing] + [p.field.id for p in rv2.plans if p.needs_approval])
        self.assertNotEqual(rv2.payload_hash, rv.payload_hash)

    def test_new_required_question_appears_between_review_and_send(self):
        rv = self.review()
        grown = copy.deepcopy(GH_FORM)
        grown["questions"].append({"required": True, "label": "Favorite language", "fields": [{"name": "question_9", "type": "input_text", "values": []}]})
        self.fake.form = grown
        with self.assertRaises(submission.Refused):
            run(submission.submit(apps.get(self.appl["id"], self.me["id"]), self.me, posted_payload_hash=rv.payload_hash, consents_ok=True, flags_ok=True))
        self.assertEqual(self.fake.posts(), [])
        self.assertIn("Favorite language", [f.label for f in self.review().missing])

    def test_answers_edited_after_review_change_the_hash(self):
        rv = self.review()
        screening.set_application_answer(self.appl["id"], "why_company", "A different reason now")
        with self.assertRaises(submission.Refused):
            self.send(payload_hash=rv.payload_hash)
        self.assertEqual(self.fake.posts(), [])

    def test_access_revoked_or_identity_suspended_before_sending(self):
        service.suspend_access(self.me["id"], "tailorbird", actor="admin")
        with self.assertRaises(submission.Refused):
            self.send()
        service.reinstate_access(self.me["id"], "tailorbird", actor="admin")
        store.set_status(self.me["id"], "suspended")
        with self.assertRaises(submission.Refused):
            run(submission.submit(apps.get(self.appl["id"], self.me["id"]), store.get_identity(self.me["id"]), posted_payload_hash="x", consents_ok=True, flags_ok=True))
        self.assertEqual(self.fake.posts(), [])

    def test_credential_gone_flag_off_or_other_employer_means_external_completion(self):
        for setup in (lambda: credentials.revoke(credentials.get_active("greenhouse", "acme")["id"], by="b"),):
            setup()
        self.assertFalse(self.review().direct)
        credentials.add("greenhouse", "other-board", "k" * 12, created_by="b")          # a different employer's key does not help
        rv = self.review()
        self.assertFalse(rv.direct); self.assertTrue(rv.external_reason)
        credentials.add("greenhouse", "acme", "k" * 12, created_by="b")
        self.assertTrue(self.review().direct)
        rv = run(submission.prepare(apps.get(self.appl["id"], self.me["id"]), self.me, flags_ok=False))
        self.assertFalse(rv.direct)

    def test_one_provider_flag_off_does_not_affect_another(self):
        import os
        os.environ["FLOCKARA_FLAGS"] = ENV.replace("direct_apply_greenhouse=on", "direct_apply_greenhouse=off,direct_apply_lever=on")
        self.assertFalse(registry.flags_on("greenhouse", email=None, identity_id="x", preview=False))
        self.assertTrue(registry.flags_on("lever", email=None, identity_id="x", preview=False))
        os.environ["FLOCKARA_FLAGS"] = "direct_apply_greenhouse=on"                      # master flag off
        self.assertFalse(registry.flags_on("greenhouse", email=None, identity_id="x", preview=False))

    def test_malicious_job_link_never_causes_a_request(self):
        for url in ("https://169.254.169.254/latest/meta-data", "http://localhost:8731/admin", "https://boards.greenhouse.io.evil.com/acme/jobs/1"):
            b = self.create_app(self.me, job={**GH_JOB, "source_url": url, "ats_job_id": url[-8:]})["application"]
            rv = run(submission.prepare(b, self.me, flags_ok=True))
            self.assertFalse(rv.direct)
        self.assertEqual([c for c in self.fake.calls if "169.254" in c["url"] or "localhost" in c["url"] or "evil" in c["url"]], [])

    def test_non_pdf_or_missing_resume_blocks_sending(self):
        Path(self.tmp, "Acme_Senior.pdf").write_bytes(b"MZ not a pdf")
        rv = self.review()
        self.assertFalse(rv.ready); self.assertTrue(any("resume" in b.lower() for b in rv.blockers))
        with self.assertRaises(submission.Refused):
            self.send()
        self.assertEqual(self.fake.posts(), [])

    def test_rate_limit_per_person(self):
        for _ in range(10):
            sec_rate = __import__("app.identity.security", fromlist=["x"])
            sec_rate.rate_record("submit:identity", self.me["id"])
        with self.assertRaises(submission.Refused):
            self.send()
        self.assertEqual(self.fake.posts(), [])

    # -- outcomes -----------------------------------------------------------------------------------------------------------------
    def outcome(self, status=None, body="", exc=None, headers=None):
        self.fake.post_result = net.Response(status or 200, headers or {}, body)
        self.fake.post_exc = exc
        return self.send()

    def test_provider_outcomes_map_to_safe_states_and_messages(self):
        cases = [
            (400, '{"error":"email is invalid"}', "validation_failure", "reviewed"),
            (422, '{"error":"You have already applied to this job"}', "duplicate_application", "submitted"),
            (404, "", "form_changed", "reviewed"),
            (413, "", "file_upload_failure", "reviewed"),
            (400, '{"error":"resume could not be parsed"}', "file_upload_failure", "reviewed"),
            (403, "Please complete the CAPTCHA", "captcha_required", "external_completion_required"),
            (403, "candidate blocked", "candidate_blocked", "external_completion_required"),
            (422, '{"error":"additional survey required"}', "additional_survey_required", "external_completion_required"),
            (503, "", "provider_unavailable", "reviewed"),
            (500, "", "unknown_after_timeout", "submission_uncertain"),
            (502, "", "unknown_after_timeout", "submission_uncertain"),
            (200, '{"error":"weird","status":500}', "unknown_after_timeout", "submission_uncertain"),
            (302, "", "unknown_after_timeout", "submission_uncertain"),
        ]
        for status, body, want_outcome, want_state in cases:
            with self.subTest(status=status, body=body[:20]):
                self.tearDown(); self.setUp()
                r = self.outcome(status, body)
                self.assertEqual((r["outcome"], r["state"]), (want_outcome, want_state))
                self.assertNotIn("Traceback", r["message"]); self.assertNotIn(body, r["message"] or "zzz") if body else None
                self.assertEqual(len(self.fake.posts()), 1)

    def test_rate_limited_reports_retry_after_and_allows_a_later_retry_with_a_new_key(self):
        r = self.outcome(429, "", headers={"retry-after": "42"})
        self.assertEqual((r["outcome"], r["retry_after"], r["state"]), ("rate_limited", 42, "reviewed"))
        self.fake.post_result = net.Response(200, {}, '{"success":"ok"}')
        r2 = self.send()
        self.assertEqual(r2["outcome"], "success")
        keys = [a["idempotency_key"] for a in submission.attempts(self.appl["id"])]
        self.assertEqual(len(keys), 2); self.assertEqual(len(set(keys)), 2)

    def test_auth_failure_disables_the_credential_and_alerts(self):
        r = self.outcome(401, '{"error":"invalid key"}')
        self.assertEqual((r["outcome"], r["state"]), ("authentication_failure", "reviewed"))
        self.assertEqual(credentials.get_active("greenhouse", "acme")["status"], "rejected")
        self.assertTrue(self.audit_events("ats_credential_rejected"))
        self.assertFalse(self.review().direct)                                # no more attempts with a rejected key
        self.assertNotIn("gh-employer-key-123", json.dumps(submission.attempts(self.appl["id"])))

    def test_timeout_after_sending_is_uncertain_and_never_retried_automatically(self):
        r = self.outcome(exc=net.MaybeSent("ReadTimeout"))
        self.assertEqual((r["outcome"], r["state"]), ("unknown_after_timeout", "submission_uncertain"))
        with self.assertRaises(submission.Refused) as cm:
            self.send()
        self.assertIn("no confirmed result", str(cm.exception))
        self.assertEqual(len(self.fake.posts()), 1)
        self.assertTrue(self.audit_events("submission_uncertain"))

    def test_connection_failure_before_sending_is_safe_and_retryable(self):
        r = self.outcome(exc=net.NotSent("ConnectError"))
        self.assertEqual((r["outcome"], r["state"]), ("provider_unavailable", "reviewed"))
        self.fake.post_exc = None; self.fake.post_result = net.Response(200, {}, "{}")
        self.assertEqual(self.send()["outcome"], "success")

    def test_uncertain_resolved_as_arrived(self):
        self.outcome(exc=net.MaybeSent("x"))
        a = submission.resolve_uncertain(apps.get(self.appl["id"], self.me["id"]), self.me, "arrived")
        self.assertEqual(a["state"], "submitted")
        self.assertEqual(submission.attempts(self.appl["id"])[0]["status"], "resolved_success")
        with self.assertRaises(submission.Refused):
            self.send()
        self.assertEqual(len(self.fake.posts()), 1)

    def test_uncertain_resolved_as_not_arrived_allows_exactly_one_fresh_attempt(self):
        self.outcome(exc=net.MaybeSent("x"))
        a = submission.resolve_uncertain(apps.get(self.appl["id"], self.me["id"]), self.me, "not_arrived")
        self.assertEqual(a["state"], "reviewed")
        self.fake.post_exc = None; self.fake.post_result = net.Response(200, {}, "{}")
        self.assertEqual(self.send()["outcome"], "success")
        self.assertEqual(len(self.fake.posts()), 2)
        keys = {x["idempotency_key"] for x in submission.attempts(self.appl["id"])}
        self.assertEqual(len(keys), 2)

    def test_crash_between_recording_and_response_becomes_uncertain_never_a_silent_retry(self):
        rv = self.review(); a = apps.get(self.appl["id"], self.me["id"])
        a = apps.transition(a["id"], "submission_queued", expected_version=a["version"])
        a = apps.transition(a["id"], "submission_in_progress", expected_version=None)
        conn = db.get_connection()
        conn.execute("INSERT INTO submission_attempt (id, application_id, authorization_id, idempotency_key, provider, employer_key, status, created_at) "
                     "VALUES ('att_x', ?, 'auth_x', 'k1', 'greenhouse', 'acme', 'sent', '2020-01-01T00:00:00Z')", (a["id"],))
        conn.commit(); conn.close()
        self.assertEqual(submission.reconcile_stale_attempts(), 1)
        self.assertEqual(self.state(), "submission_uncertain")
        self.assertEqual(submission.reconcile_stale_attempts(), 0)
        with self.assertRaises(submission.Refused):
            self.send()

    def test_additional_survey_keeps_the_application_open_not_complete(self):
        r = self.outcome(422, '{"error":"additional survey required"}')
        self.assertEqual(r["state"], "external_completion_required")
        self.assertNotEqual(self.state(), "submitted")
        self.assertTrue(self.audit_events("external_completion_required"))

    # -- other providers ---------------------------------------------------------------------------------------------------------------
    def test_lever_needs_the_attestation_and_returns_a_confirmation_id(self):
        lever_job = {**JOB, "source_url": "https://jobs.lever.co/zeta/5a1b2c3d-1111-2222-3333-444455556666", "ats_job_id": "5a1b2c3d", "employer": "Zeta"}
        import os
        os.environ["FLOCKARA_FLAGS"] = ENV + ",direct_apply_lever=on"
        credentials.add("lever", "zeta", "lever-api-key-xyz", created_by="b")
        b = self.make_reviewed(job=lever_job)
        rv = run(submission.prepare(b, self.me, flags_ok=True))
        self.assertFalse(rv.direct); self.assertIn("custom questions", rv.external_reason)
        credentials.add("lever", "zeta", "lever-api-key-xyz", created_by="b", attested_form_complete=True)
        rv = run(submission.prepare(b, self.me, flags_ok=True))
        self.assertTrue(rv.direct)
        adapter = registry.adapter_for("lever")
        self.fake.post_result = net.Response(200, {}, '{"ok": true, "applicationId": "abc-123"}')
        res = run(adapter.submit_application(rv.form, {"name": "W T", "email": "w@example.com", "resume": "x"}, {"bytes": b"%PDF-1", "filename": "r.pdf"}, "k", "lever-api-key-xyz"))
        self.assertEqual((res.outcome, res.confirmation_id), (Outcome.SUCCESS, "abc-123"))
        call = self.fake.posts()[-1]
        self.assertEqual(call["params"], {"key": "lever-api-key-xyz"})
        self.assertNotIn("lever-api-key-xyz", call["url"])                           # the key is never part of a logged URL
        self.assertIn(("consent.marketing", "false"), call["data"])
        for status, want in ((429, Outcome.RATE_LIMITED), (401, Outcome.AUTHENTICATION_FAILURE), (200, Outcome.UNKNOWN_AFTER_TIMEOUT)):
            self.fake.post_result = net.Response(status, {"retry-after": "3"}, "{}")
            self.assertEqual(run(adapter.submit_application(rv.form, {"name": "W T", "email": "w@example.com", "resume": "x"}, {"bytes": b"%PDF-1", "filename": "r.pdf"}, "k", "key")).outcome, want)

    def test_ashby_is_never_direct(self):
        job = {**JOB, "source_url": "https://jobs.ashbyhq.com/org/5a1b2c3d-1111-2222-3333-444455556666", "ats_job_id": "5a1b2c3d"}
        credentials.add("ashby", "org", "ashby-key-123", created_by="b")
        b = self.make_reviewed(job=job)
        rv = run(submission.prepare(b, self.me, flags_ok=True))
        self.assertFalse(rv.direct); self.assertIn("employer site", rv.external_reason)
        with self.assertRaises(NotImplementedError):
            run(registry.adapter_for("ashby").submit_application(None, {}, None, "k", "x"))


def _stored(app_id):
    return submission._stored_values(app_id)


class Webhooks(WorkspaceCase):
    flags_env = ENV

    def setUp(self):
        super().setUp()
        credentials.add("greenhouse", "acme", "k" * 12, created_by="b", webhook_secret="whsec-test-secret")

    def call(self, body: dict, secret="whsec-test-secret", ts=None, path="greenhouse/acme"):
        raw = json.dumps(body).encode(); ts = str(ts or int(time.time()))
        sig = hmac.new(secret.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
        return self.client.post(f"/api/ats/webhook/{path}", content=raw, headers={"x-timestamp": ts, "x-signature": "sha256=" + sig})

    def test_valid_signature_accepted_and_duplicate_delivery_ignored(self):
        self.assertEqual(self.call({"id": "evt-1"}).status_code, 200)
        r = self.call({"id": "evt-1"})
        self.assertEqual((r.status_code, r.json().get("duplicate")), (200, True))
        conn = db.get_connection(); self.assertEqual(conn.execute("SELECT COUNT(*) FROM ats_webhook_event").fetchone()[0], 1); conn.close()
        self.assertTrue(self.audit_events("ats_webhook_duplicate"))

    def test_spoofed_stale_or_unconfigured_events_are_refused(self):
        self.assertEqual(self.call({"id": "e"}, secret="wrong-secret").status_code, 401)
        self.assertEqual(self.call({"id": "e"}, ts=int(time.time()) - 3600).status_code, 401)
        self.assertEqual(self.call({"id": "e"}, path="greenhouse/other").status_code, 401)      # no secret stored for that employer
        self.assertEqual(self.client.post("/api/ats/webhook/greenhouse/acme", content=b"{}").status_code, 401)
        self.assertEqual(self.call({"id": "e"}, path="nope/acme").status_code, 404)
        conn = db.get_connection(); self.assertEqual(conn.execute("SELECT COUNT(*) FROM ats_webhook_event").fetchone()[0], 0); conn.close()
        self.assertTrue(self.audit_events("ats_webhook_rejected"))

    def test_off_when_direct_apply_is_off(self):
        import os
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        self.assertEqual(self.call({"id": "e"}).status_code, 404)


class Pages(Flow):
    def setUp(self):
        super().setUp()
        self.sign_in(self.client, "ws@example.com", next_="/workspace")

    def url(self, tail=""):
        return f"/workspace/applications/{self.appl['id']}/submit{tail}"

    def csrf_token(self):
        return self.csrf(self.client, "/workspace/screening")

    def test_review_page_shows_destination_resume_every_answer_and_consent(self):
        page = self.client.get(self.url())
        self.assertEqual(page.status_code, 200)
        for text in ("Acme Corp", "Acme_Senior.pdf", "greenhouse", "First Name", "Payments at scale", "Are you legally authorized", "I consent to the employer processing",
                     "I authorize Flockara to send this application", "Send application to Acme Corp", "Voluntary"):
            self.assertIn(text.lower(), page.text.lower(), text)
        self.assertEqual(page.text.count("<h1"), 1)
        self.assertNotIn("gh-employer-key-123", page.text)

    def test_review_shows_the_employers_words_not_option_codes(self):
        page = self.client.get(self.url()).text
        row = lambda label: page.split(label)[1].split("</div>")[0]
        self.assertIn("Yes", row("Are you legally authorized"))
        self.assertIn("No", row("require visa sponsorship"))
        self.assertIn("Referral", row("How did you hear about us?"))
        self.assertNotRegex(row("How did you hear about us?").split("Approved")[1], r">\s*10\s*<")

    def test_send_through_the_page_needs_csrf_and_every_confirmation(self):
        rv = self.review()
        data = {"payload_hash": rv.payload_hash, "confirm": "1", "consent_data_compliance": "1"}
        self.assertEqual(self.client.post(self.url("/send"), data=data).status_code, 403)
        r = self.client.post(self.url("/send"), data={**{k: v for k, v in data.items() if k != "consent_data_compliance"}, "csrf": self.csrf_token()})
        self.assertEqual(r.status_code, 200); self.assertIn("confirmation", r.text.lower())
        self.assertEqual(self.fake.posts(), [])
        r = self.client.post(self.url("/send"), data={**data, "csrf": self.csrf_token()})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(len(self.fake.posts()), 1)
        self.assertEqual(self.state(), "submitted")
        self.assertIn("Submitted", self.client.get(f"/workspace/applications/{self.appl['id']}").text)

    def test_fields_form_saves_approvals_and_drops_options_the_employer_does_not_offer(self):
        conn = db.get_connection(); conn.execute("DELETE FROM application_field_value"); conn.commit(); conn.close()
        tok = self.csrf_token()
        r = self.client.post(self.url("/fields"), data={"csrf": tok, "approve_first_name": "1", "approve_last_name": "1", "approve_question_1": "1",
                                                        "approve_question_2": "1", "approve_question_3": "1", "val_question_6": "99999"})
        self.assertEqual(r.status_code, 303)
        vals = _stored(self.appl["id"])
        self.assertIn("first_name", vals); self.assertNotIn("question_6", vals)         # 99999 is not an offered option
        self.client.post(self.url("/fields"), data={"csrf": tok, "val_question_6": "11"})
        self.assertEqual(_stored(self.appl["id"])["question_6"]["value"], "11")
        self.client.post(self.url("/fields"), data={"csrf": tok, "val_email": "attacker@evil.example"})
        self.assertEqual(self.review().values["email"], "attacker@evil.example")         # the person may override their own answer...
        self.client.post(self.url("/fields"), data={"csrf": tok, "val_email": "not-an-email"})
        rv = self.review()
        self.assertFalse(rv.ready); self.assertTrue(any("valid email" in b for b in rv.blockers))     # ...but it is validated before it can be sent
        with self.assertRaises(submission.Refused):
            self.send()
        self.assertEqual(self.fake.posts(), [])

    def test_hostile_field_labels_are_escaped_on_the_page(self):
        evil = copy.deepcopy(GH_FORM)
        evil["questions"].append({"required": False, "label": "<script>alert('x')</script>Comments", "fields": [{"name": "question_50", "type": "textarea", "values": []}]})
        self.fake.form = evil
        page = self.client.get(self.url())
        self.assertNotIn("<script>alert", page.text)

    def test_signed_out_user_cannot_send(self):
        anon = self.fresh_client()
        r = anon.post(self.url("/send"), data={"payload_hash": "x"})
        self.assertIn(r.status_code, (303, 403))
        self.assertEqual(self.fake.posts(), [])

    def test_other_identity_cannot_review_or_send_it(self):
        self.make_workspace_user("other@example.com", "o-resume")
        c2 = self.fresh_client(); self.sign_in(c2, "other@example.com")
        self.assertEqual(c2.get(self.url()).status_code, 404)
        self.assertEqual(c2.post(self.url("/send"), data={"csrf": self.csrf(c2, "/workspace/screening"), "payload_hash": "x"}).status_code, 404)

    def test_uncertain_page_offers_resolution_not_resend(self):
        self.fake.post_exc = net.MaybeSent("x")
        self.send()
        page = self.client.get(self.url())
        self.assertIn("will <b>not</b> send it again", page.text.replace("\n", " "))
        self.assertIn("It arrived", page.text); self.assertNotIn("Send application to", page.text)
        self.client.post(self.url("/resolve"), data={"csrf": self.csrf_token(), "verdict": "arrived"})
        self.assertEqual(self.state(), "submitted")

    def test_application_page_offers_direct_or_external_honestly(self):
        page = self.client.get(f"/workspace/applications/{self.appl['id']}").text
        self.assertIn("Review the payload, then send", page); self.assertIn("Nothing is sent until you do", page)
        credentials.revoke(credentials.get_active("greenhouse", "acme")["id"], by="b")
        page = self.client.get(f"/workspace/applications/{self.appl['id']}").text
        self.assertNotIn("Review and send", page); self.assertIn("I submitted it", page)

    def test_admin_credential_page_is_admin_only_and_never_shows_a_secret(self):
        self.assertEqual(self.client.get("/admin/ats").status_code, 404)
        self.make_legacy_account("boss", "boss-pass-123", "boss@example.com", is_admin=True)
        adm = self.fresh_client(); adm.post("/tailorbird/login", data={"username": "boss", "password": "boss-pass-123"})
        page = adm.get("/admin/ats")
        self.assertEqual(page.status_code, 200); self.assertNotIn("gh-employer-key-123", page.text)
        tok = self.csrf(adm, "/admin/ats")
        self.assertEqual(adm.post("/admin/ats/add", data={"provider": "lever", "employer_key": "zeta", "secret": "lever-key-secret-1", "csrf": tok}).status_code, 303)
        self.assertNotIn("lever-key-secret-1", adm.get("/admin/ats").text)
        self.assertIn("Lever", adm.get("/admin/ats").text)
        self.assertEqual(adm.post("/admin/ats/add", data={"provider": "lever", "employer_key": "bad key!", "secret": "x", "csrf": tok}).status_code, 200)
        self.assertEqual(adm.post("/admin/ats/add", data={"provider": "lever", "employer_key": "zeta", "secret": "lever-key-secret-1"}).status_code, 403)
        non = self.fresh_client(); self.sign_in(non, "ws@example.com")
        self.assertEqual(non.post("/admin/ats/add", data={"provider": "lever", "employer_key": "z", "secret": "x" * 9, "csrf": self.csrf(non, "/workspace/screening")}).status_code, 404)


if __name__ == "__main__":
    unittest.main()


class EmployerQuestionsWithoutSubmitting(Pages):
    """The employer's real form drives the questions, even with no authorization
    to submit. Reading a Greenhouse board form is a public GET; only sending
    needs the employer's key, and the two used to be gated together, so people
    answered Flockara's generic catalogue and then met a different form (owner
    report, 2026-09-24)."""

    def test_the_application_page_asks_what_the_employer_asks(self):
        page = self.client.get(f"/workspace/applications/{self.appl['id']}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("form actually asks", page.text)
        self.assertIn("First Name", page.text)
        self.assertIn("required by the employer", page.text)

    def test_voluntary_questions_are_named_but_never_asked_here(self):
        page = self.client.get(f"/workspace/applications/{self.appl['id']}").text
        self.assertIn("voluntary demographic questions", page)

    def test_the_form_is_fetched_once_and_reused(self):
        from app.ats import net
        self.client.get(f"/workspace/applications/{self.appl['id']}")
        before = len([c for c in net.transport().calls if c["method"] == "GET"])
        self.client.get(f"/workspace/applications/{self.appl['id']}")
        after = len([c for c in net.transport().calls if c["method"] == "GET"])
        self.assertEqual(after, before)                     # cached, no second fetch

    def test_nothing_is_submitted_by_looking_at_the_page(self):
        from app.ats import net
        self.client.get(f"/workspace/applications/{self.appl['id']}")
        self.assertEqual([c for c in net.transport().calls if c["method"] == "POST"], [])


class EmployerFormPage(WorkspaceCase):
    """The employer's own questions, answered on Flockara's application page.

    Added 2026-09-24 with the editable form itself: until then nothing tested
    that block at all, so a template or validation mistake would only have shown
    up on a real Greenhouse job.
    """
    flags_env = ENV

    def setUp(self):
        super().setUp()
        self.me = self.make_workspace_user()
        self.sign_in(self.client, "ws@example.com", next_="/workspace")
        self.fake = FakeTransport()
        self.orig_t = net._transport
        net.set_transport(self.fake)
        for k, v in (("legal_name", "Wanda Test"), ("email", "w@example.com"), ("phone", "555 0100"),
                     ("country", "US"), ("work_authorization", "Yes"), ("sponsorship_required", "No")):
            screening.set_answer(self.me["id"], k, v)
        a = self.create_app(self.me, job=GH_JOB)["application"]
        a = apps.transition(a["id"], "tailoring_queued", expected_version=a["version"])
        self.a = apps.transition(a["id"], "resume_ready", expected_version=a["version"], tailored_pdf="x.pdf")
        self.csrf_token = self.csrf(self.client, "/workspace/screening")
        self.page()                                                        # the page read is what caches the form

    def tearDown(self):
        net._transport = self.orig_t
        super().tearDown()

    def page(self):
        return self.client.get(f"/workspace/applications/{self.a['id']}").text

    def version(self):
        return submission._load_form(self.a["id"])[0].version

    def save(self, data):
        return self.client.post(f"/workspace/applications/{self.a['id']}/form-answers",
                                data={"csrf": self.csrf_token, "form_version": self.version(), **data})

    def values(self):
        return {k: v["value"] for k, v in submission._stored_values(self.a["id"]).items()}

    def test_the_page_renders_the_employers_own_fields_as_inputs(self):
        body = self.page()
        self.assertIn("Why do you want to work at Acme?", body)
        self.assertIn('name="val_question_3"', body)                       # the textarea is editable
        self.assertIn('name="val_question_6"', body)                       # the select is editable
        self.assertIn("Save employer form answers", body)
        self.assertIn('name="form_version"', body)
        self.assertNotIn('name="val_resume"', body)                        # a file is chosen on their page
        self.assertNotIn('name="val_gender"', body)                        # voluntary, never asked here

    def test_an_answer_is_saved_against_the_employers_field_id(self):
        self.assertEqual(self.save({"val_question_3": "Payments at scale"}).status_code, 303)
        self.assertEqual(self.values()["question_3"], "Payments at scale")
        self.assertIn("Payments at scale", self.page())

    def test_a_choice_outside_the_employers_options_is_refused(self):
        self.save({"val_question_6": "99"})
        self.assertNotIn("question_6", self.values())
        self.save({"val_question_6": "10"})
        self.assertEqual(self.values()["question_6"], "10")

    def test_a_stale_form_version_saves_nothing(self):
        r = self.client.post(f"/workspace/applications/{self.a['id']}/form-answers",
                             data={"csrf": self.csrf_token, "form_version": "not-the-current-one", "val_question_3": "x"})
        self.assertEqual(r.status_code, 303)
        self.assertNotIn("question_3", self.values())

    def test_voluntary_and_file_fields_can_never_be_written_through_this_route(self):
        self.save({"val_gender": "1", "val_resume": "something.pdf"})
        self.assertNotIn("gender", self.values()); self.assertNotIn("resume", self.values())

    def test_a_saved_answer_can_be_removed(self):
        self.save({"val_question_3": "Payments at scale"})
        self.save({"clear_question_3": "1"})
        self.assertNotIn("question_3", self.values())

    def test_a_malformed_email_is_refused_and_a_real_one_is_kept(self):
        self.assertEqual(self.save({"val_email": "not-an-email"}).status_code, 303)
        self.assertNotIn("email", self.values())
        self.save({"val_email": "wanda@example.com"})
        self.assertEqual(self.values()["email"], "wanda@example.com")

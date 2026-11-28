"""A fake provider for tests: a scripted transport that records every request."""

from __future__ import annotations

import asyncio

from app.ats import net

GH_FORM = {
    "title": "Senior Backend Engineer",
    "questions": [
        {"required": True, "label": "First Name", "fields": [{"name": "first_name", "type": "input_text", "values": []}]},
        {"required": True, "label": "Last Name", "fields": [{"name": "last_name", "type": "input_text", "values": []}]},
        {"required": True, "label": "Email", "fields": [{"name": "email", "type": "input_text", "values": []}]},
        {"required": False, "label": "Phone", "fields": [{"name": "phone", "type": "input_text", "values": []}]},
        {"required": True, "label": "Resume/CV", "fields": [{"name": "resume", "type": "input_file", "values": []}]},
        {"required": False, "label": "Cover Letter", "fields": [{"name": "cover_letter", "type": "input_file", "values": []}]},
        {"required": True, "label": "Are you legally authorized to work in the United States?",
         "fields": [{"name": "question_1", "type": "multi_value_single_select", "values": [{"label": "Yes", "value": 1}, {"label": "No", "value": 0}]}]},
        {"required": True, "label": "Will you now or in the future require visa sponsorship?",
         "fields": [{"name": "question_2", "type": "multi_value_single_select", "values": [{"label": "Yes", "value": 1}, {"label": "No", "value": 0}]}]},
        {"required": True, "label": "Why do you want to work at Acme?", "fields": [{"name": "question_3", "type": "textarea", "values": []}]},
        {"required": False, "label": "LinkedIn Profile", "fields": [{"name": "question_4", "type": "input_text", "values": []}]},
        {"required": False, "label": "What is your desired salary?", "fields": [{"name": "question_5", "type": "input_text", "values": []}]},
        {"required": True, "label": "How did you hear about us?",
         "fields": [{"name": "question_6", "type": "multi_value_single_select", "values": [{"label": "Referral", "value": 10}, {"label": "Job board", "value": 11}]}]},
    ],
    "compliance": [{"type": "eeoc", "description": "voluntary", "questions": [
        {"required": False, "label": "Gender", "fields": [{"name": "gender", "type": "multi_value_single_select",
                                                             "values": [{"label": "Female", "value": 1}, {"label": "Male", "value": 2}, {"label": "Decline", "value": 3}]}]}]}],
    "demographic_questions": {"header": "Survey", "questions": [{"id": 1, "label": "Race", "required": False, "type": "multi_value_single_select", "answer_options": []}]},
    "data_compliance": [{"type": "gdpr", "requires_consent": True, "retention_period": 365}],
}


# Shaped like a real board's response (fetched read-only from a live Greenhouse board on 2026-09-21):
# resume and resume_text as alternatives, geocoding fields, an "acknowledge" checkbox named with [],
# a free text "how did you hear" question, a data_compliance block that requires nothing.
GH_REAL_SHAPE = {
    "title": "Engineer",
    "questions": [
        {"required": True, "label": "First Name", "fields": [{"name": "first_name", "type": "input_text", "values": []}]},
        {"required": True, "label": "Last Name", "fields": [{"name": "last_name", "type": "input_text", "values": []}]},
        {"required": True, "label": "Email", "fields": [{"name": "email", "type": "input_text", "values": []}]},
        {"required": True, "label": "Phone", "fields": [{"name": "phone", "type": "input_text", "values": []}]},
        {"required": True, "label": "Resume/CV", "fields": [{"name": "resume", "type": "input_file", "values": []}, {"name": "resume_text", "type": "textarea", "values": []}]},
        {"required": False, "label": "Cover Letter", "fields": [{"name": "cover_letter", "type": "input_file", "values": []}, {"name": "cover_letter_text", "type": "textarea", "values": []}]},
        {"required": True, "label": "How did you hear about this job?", "fields": [{"name": "question_11", "type": "input_text", "values": []}]},
        {"required": True, "label": "Please review and acknowledge the Candidate Privacy Policy.",
         "description": "<p><a href=\"https://example.com/privacy\">Policy</a></p>",
         "fields": [{"name": "question_12[]", "type": "multi_value_multi_select", "values": [{"label": "Acknowledge", "value": 101}]}]},
    ],
    "location_questions": [{"required": True, "label": "Location", "fields": [{"name": "location", "type": "input_text", "values": []}]},
                           {"required": True, "label": "Latitude", "fields": [{"name": "latitude", "type": "input_hidden", "values": []}]},
                           {"required": True, "label": "Longitude", "fields": [{"name": "longitude", "type": "input_hidden", "values": []}]}],
    "compliance": [], "demographic_questions": {}, "data_compliance": [{"type": "gdpr", "requires_consent": False, "requires_processing_consent": False}],
}


class FakeTransport:
    """script: list of callables or Responses consumed per matching call."""

    def __init__(self):
        self.calls: list[dict] = []
        self.form = GH_FORM
        self.form_status = 200
        self.post_result = net.Response(200, {}, '{"success":"Candidate successfully created"}')
        self.post_exc: Exception | None = None
        self.forms_seq: list[dict] | None = None
        self.lever_form = {"text": "Lever posting"}

    async def request(self, provider, method, url, *, headers=None, params=None, data=None, files=None, json=None):
        net.assert_allowed(provider, url)
        await asyncio.sleep(0.005)          # a real network call yields; without this concurrent requests never truly overlap
        self.calls.append({"provider": provider, "method": method, "url": url, "headers": headers or {}, "params": params or {},
                           "data": data, "files": files})
        if method == "GET":
            if provider == "lever":
                return net.Response(200, {}, __import__("json").dumps(self.lever_form))
            form = self.forms_seq.pop(0) if self.forms_seq else self.form
            return net.Response(self.form_status, {}, __import__("json").dumps(form))
        if self.post_exc:
            raise self.post_exc
        return self.post_result

    def posts(self):
        return [c for c in self.calls if c["method"] == "POST"]

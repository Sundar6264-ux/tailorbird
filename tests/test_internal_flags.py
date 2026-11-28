"""Approved internal users by immutable identity id (2026-09-26): an email can
change hands, an id cannot, so FLOCKARA_INTERNAL_IDS is the primary route and an
email counts only while verified. Flockara decides flags for Job Portal and sends
the list with the token.

    ./venv/bin/python -m unittest tests.test_internal_flags
"""

from __future__ import annotations

import os
import unittest

from app import flags
from app.identity import service, store
from app.intelligence import access
from tests.base import AppCase
from tests.test_identity_oauth import Authorize


class _Env:
    def __init__(self, **values):
        self.values, self.saved = values, {}

    def __enter__(self):
        for k, v in self.values.items():
            self.saved[k] = os.environ.get(k)
            os.environ[k] = v

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


class InternalByIdentity(AppCase):
    flags_env = "unified_identity=on,fit_intelligence=internal"

    def test_the_immutable_id_is_enough(self):
        ident = self.make_identity("someone@example.com")
        with _Env(FLOCKARA_INTERNAL_IDS=ident["id"], FLOCKARA_INTERNAL_EMAILS=""):
            self.assertTrue(flags.for_identity("fit_intelligence", store.get_identity(ident["id"])))
        with _Env(FLOCKARA_INTERNAL_IDS="fid_other", FLOCKARA_INTERNAL_EMAILS=""):
            self.assertFalse(flags.for_identity("fit_intelligence", store.get_identity(ident["id"])))

    def test_an_email_counts_only_once_verified(self):
        verified = self.make_identity("owner@example.com")
        unverified = self.make_identity("owner2@example.com", verified=False)
        with _Env(FLOCKARA_INTERNAL_IDS="", FLOCKARA_INTERNAL_EMAILS="owner@example.com,owner2@example.com"):
            self.assertTrue(flags.for_identity("fit_intelligence", store.get_identity(verified["id"])))
            self.assertFalse(flags.for_identity("fit_intelligence", store.get_identity(unverified["id"])))

    def test_tailoring_gate_uses_the_linked_identity_not_the_account_email(self):
        slug = self.make_legacy_account("tb", "tb-pass-1234", "owner@example.com")
        with _Env(FLOCKARA_INTERNAL_IDS="", FLOCKARA_INTERNAL_EMAILS="owner@example.com"):
            self.assertFalse(access.enabled_for_account(slug))         # the account's own email alone: no
        ident = self.make_identity("person@example.com")
        store.create_link(ident["id"], "tailorbird", slug, "admin")
        with _Env(FLOCKARA_INTERNAL_IDS=ident["id"], FLOCKARA_INTERNAL_EMAILS=""):
            self.assertTrue(access.enabled_for_account(slug))
        admin = self.make_legacy_account("boss", "boss-pass-1234", "b@example.com", is_admin=True)
        self.assertTrue(access.enabled_for_account(admin))


class TokenCarriesFlags(Authorize):
    flags_env = "unified_identity=on,fit_intelligence=internal,workspace_navigation=on"

    def test_the_token_lists_the_flags_this_identity_has(self):
        with _Env(FLOCKARA_INTERNAL_IDS=self.ident["id"]):
            self.signed_in_with_access()
            body = self.token(self.code_from(self.authorize())).json()
        self.assertIn("fit_intelligence", body["flags"])
        self.assertIn("workspace_navigation", body["flags"])

    def test_not_internal_means_not_listed(self):
        with _Env(FLOCKARA_INTERNAL_IDS="fid_other", FLOCKARA_INTERNAL_EMAILS=""):
            self.signed_in_with_access()
            body = self.token(self.code_from(self.authorize())).json()
        self.assertNotIn("fit_intelligence", body["flags"])
        self.assertIn("unified_identity", body["flags"])


if __name__ == "__main__":
    unittest.main()

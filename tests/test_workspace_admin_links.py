"""Workspace links to the admin pages for the Tailorbird admin session only
(2026-11-04: /admin/access and its siblings had no link anywhere).

    ./venv/bin/python -m unittest tests.test_workspace_admin_links
"""

from app import auth
from tests import test_workspace_flow as wf


class AdminLinks(wf.TailoringBase):
    def setUp(self):
        super().setUp()
        self.client.cookies.clear()
        self.sign_in(self.client, "ws@example.com", next_="")

    def as_admin(self, on: bool):
        slug = self.tb_slug
        auth.get_session = lambda request: {"slug": slug, "session_id": "s", "is_admin": on}

    def test_admin_sees_the_links_in_the_menu_and_settings(self):
        self.as_admin(True)
        settings = self.client.get("/workspace/settings").text
        for path in ("/admin/access", "/admin/flockara-accounts", "/admin/ats", "/admin/metrics"):
            self.assertIn(f'{path}"', settings, path)
        menu = self.client.get("/workspace/applications").text
        nav = menu[menu.index('class="ws-nav"'):]
        self.assertIn("/admin/access", nav[:nav.index("</nav>")])

    def test_everyone_else_sees_none_of_them(self):
        self.as_admin(False)
        for page in ("/workspace/settings", "/workspace/applications", "/workspace"):
            self.assertNotIn("/admin/access", self.client.get(page).text, page)


if __name__ == "__main__":
    import unittest
    unittest.main()

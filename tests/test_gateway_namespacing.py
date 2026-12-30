"""Gateway-namespacing behavior (#87): profile is root-first.

Behind campus-gateway the X-Forwarded-Prefix (/profile) moves into
SCRIPT_NAME (PrefixFix, flask-campus#50), so the canonical root rules
answer the gateway's /profile/* dispatch and every url_for — static
assets included — emits the namespace-ful shape. The #87 acceptance:
the signed-in page loads /profile/static/style.css with a 200 (before
this change the stylesheet 404'd and every page rendered unstyled).
"""

import os
import unittest
from types import SimpleNamespace

# Default to CI's dummy values so the suite runs without local setup.
# CAMPUS_BASE_URL: the SDK (v0.11.4) resolves the auth service URL when
# the login manager's context hook checks the session — the gateway
# origin answers it without local per-service vars (no network traffic
# happens: an anonymous request has no session cookie to look up).
for _var, _value in (
    ("CLIENT_ID", "test-client-id"),
    ("CLIENT_SECRET", "test-client-secret"),
    ("PUBLIC_URL", "http://localhost:5000"),
    ("CAMPUS_BASE_URL", "https://campus.nyjc.app"),
):
    os.environ.setdefault(_var, _value)

import flask  # noqa: E402 -- after the env defaults

GATEWAY = {"X-Forwarded-Prefix": "/profile"}
USER_ID = "student@nyjc.edu.sg"


def _test_user_injection():
    """Signed-in g.user for gateway requests marked ?as=staff.

    Registered once at import: Flask forbids before_request after the
    app has served its first request, and the smoke tests share this
    module-level app. The namespace signal is script_root — PrefixFix
    consumes the X-Forwarded-Prefix header at the WSGI layer before
    hooks run, so script_root is what survives to request time. The
    marker param keeps origin-shape and anonymous tests anonymous.
    """
    if (flask.request.script_root == "/profile"
            and flask.request.args.get("as") == "staff"):
        flask.g.user = SimpleNamespace(id=USER_ID)


class GatewayNamespacingTest(unittest.TestCase):
    """The app behind the gateway, at the /profile namespace."""

    @classmethod
    def setUpClass(cls):
        import main
        main.app.config["TESTING"] = True
        main.app.secret_key = "gateway-test-secret"
        main.app.before_request(_test_user_injection)
        cls.main = main

    def setUp(self):
        self.client = self.main.app.test_client()

    def _signed_in(self, path: str):
        """GET a gateway path as the fake signed-in staff user."""
        return self.client.get(
            path,
            headers=GATEWAY,
            query_string={"as": "staff"},
        )

    def test_profile_page_serves_at_the_gateway_shape(self):
        """/profile/ strips to / and answers the profile page — the
        gateway URL users know is unchanged (#87)."""
        response = self._signed_in("/profile/")
        self.assertEqual(response.status_code, 200)

    def test_static_assets_are_namespaced_behind_the_gateway(self):
        """The #87 acceptance: the page links the namespaced stylesheet
        and the gateway shape answers 200 — no more unstyled pages."""
        response = self._signed_in("/profile/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'href="/profile/static/', response.data)
        style = self.client.get(
            "/profile/static/style.css", headers=GATEWAY)
        self.assertEqual(style.status_code, 200)

    def test_static_stays_root_shaped_on_the_origin(self):
        """No header, no namespace: the origin-domain shape still
        answers directly (#87's no-op-when-absent guarantee)."""
        style = self.client.get("/static/style.css")
        self.assertEqual(style.status_code, 200)

    def test_anonymous_profile_hit_namespaces_the_signin_next(self):
        """A signed-out /profile/ goes to the namespaced sign-in with
        the namespace-ful next= (fc#57 spelling): post-login returns
        to the profile page instead of landing on campus.auth's
        surface."""
        response = self.client.get("/profile/", headers=GATEWAY)
        self.assertEqual(response.status_code, 302)
        location = response.headers["Location"]
        self.assertTrue(
            location.endswith("/profile/login?next=/profile/"), location)

    def test_health_serves_at_the_gateway_shape(self):
        """/profile/health strips to /health — the fleet liveness
        route answers at the gateway too."""
        response = self.client.get("/profile/health", headers=GATEWAY)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"ok")

    def test_gateway_integrations_shapes_reach_the_canonical_rules(self):
        """/profile/integrations strips to /integrations: the page
        route and the connect entry answer behind the gateway (the
        literal /profile/* aliases are never consulted — the strip
        happens first)."""
        page = self._signed_in("/profile/integrations")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Google Classroom", page.data)

    def test_connect_link_emits_the_gateway_shape(self):
        """The integrations page's Connect link carries the namespace
        behind the gateway (#87: server-built URLs must not point at
        unroutable gateway-root paths)."""
        page = self._signed_in("/profile/integrations")
        self.assertIn(b'href="/profile/integrations/classroom/connect',
                      page.data)


if __name__ == "__main__":
    unittest.main()

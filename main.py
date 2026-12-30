"""Main program file for Campus Profile"""

import os
import secrets

import flask
from campus import flask_campus
from campus.common import env
from campus.common.utils import url as campus_url
from campus.flask_campus.audit import init_journeys
from campus.flask_campus.audit import init_tracing as init_audit_tracing
from campus.model import Integration, User
from campus_python import Campus, errors

import integrations

app = flask.Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY")

# Fleet session cookie naming (campus docs/development-guidelines.md,
# campus#1290): Flask's default "session" cookie would clobber every
# other campus app's session on the shared gateway hostname (and they
# would clobber ours). No migration — sessions are ephemeral; users
# just re-login (#73).
app.config["SESSION_COOKIE_NAME"] = "campus_profile_session"

# Trace producer (campus#816): record profile requests as audit spans,
# with SDK calls landing as child spans. Opt-in via AUDIT_API_KEY +
# AUDIT_TRACING_ENABLED; see campus docs/audit-tracing.md. Read once at
# startup — flipping the flag is a redeploy.
if env.get_flag("AUDIT_TRACING_ENABLED", False):
    init_audit_tracing(app)

# Action journeys (campus#828): one user-initiated episode — the page
# load that began it, its XHRs and form posts, and the server-to-server
# calls they spawn — groups as one journey in the audit UI. Navigations
# mint; the sliding campus_action_journey cookie carries the episode;
# SDK calls forward the journey.
init_journeys(app)

def debug():
    """Run to enable debug mode."""
    app.debug = True
    print("Running in debug mode!")

client = Campus(timeout=30, mode="server")

login_manager = flask_campus.OAuthLoginManager(
    campus_client=client,
    # Public landing page: logging out must not redirect into a
    # login-protected route, or the user is bounced straight back
    # into the OAuth flow. The landing lives at /welcome (#87) so the
    # root can be the signed-in profile page — behind the gateway
    # /profile/ strips to / (PrefixFix), keeping the gateway URL
    # users know unchanged.
    default_endpoint="get_index_page",
    # Root-first mounting (#87): init_app installs PrefixFix
    # (flask-campus#50), which namespaces the auth blueprint and every
    # url_for from the gateway's X-Forwarded-Prefix (/profile) — no
    # app-side mount. login_prefix must NOT be combined with the
    # header mount (fc#50 do-not-combine: it doubles the namespace).
    # The OAuth callback URL mints as PUBLIC_URL + SCRIPT_NAME +
    # /finalize_login: behind the gateway that is
    # https://campus.nyjc.app/profile/finalize_login — the exact shape
    # registered in campus#1291 on 2026-11-27 — so no registry change
    # ships with this. The literal /profile/* page routes below live
    # on as origin-shape redirects.
)

login_manager.init_app(app)


@app.template_filter("timestamp")
def timestamp(value, fmt: str = "%Y-%m-%d") -> str:
    """Format a campus DateTime (a string subclass) for display."""
    if not value:
        return "Unknown"
    try:
        return value.to_datetime().strftime(fmt)
    except AttributeError:
        return str(value)


@app.get("/welcome")
def get_index_page():
    """The landing page for users who are not signed into the
    application yet. Public: it stays the logout target
    (default_endpoint above) — the root is the signed-in profile page
    now (#87).
    """
    return flask.render_template("index.html")

@app.get("/health")
def get_health():
    """Fleet liveness (#842): every deployment serves GET /health with
    a plain answer that never touches storage or downstream services,
    so a healthcheck can tell a deploy that booted from one that 500s
    on every page (the #1107 incident mode).
    """
    return "ok"

@app.get("/")
@login_manager.login_required
def get_profile_page():
    """Profile page — the app's main page, at the root-first shape
    (#87). Behind the gateway /profile/ strips here (PrefixFix,
    flask-campus#50), so the gateway URL is unchanged; on the origin
    domain / serves it directly and /profile/ redirects in.
    Requires the user to be logged in already.
    """
    user: User = flask.g.user

    return flask.render_template('profile.html', user=user)

# Session-bound CSRF token for form posts (#61): minted when the
# integrations page renders, echoed by a hidden form field, and
# checked on POST — a request without a matching pair was not
# initiated by this app.
CSRF_SESSION_KEY = "csrf_token"


def _csrf_token() -> str:
    """Return this session's CSRF token, minting one on first use."""
    token = flask.session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe()
        flask.session[CSRF_SESSION_KEY] = token
    return token


@app.get("/integrations")
@login_manager.login_required
def get_integrations_page():
    """Integrations page. Requires the user to be logged in already."""
    user: User = flask.g.user

    try:
        registry = integrations.fetch_registry(client)
    except errors.APIError:
        # Without the registry there is nothing to render; the warning
        # beats a 500 for a transient campus outage.
        flask.flash(
            "Could not load the integrations catalog from Campus."
            " Try again in a moment.",
            "warning",
        )
        return flask.render_template(
            "integrations.html", connections=[], csrf_token=_csrf_token())

    try:
        connections = integrations.fetch_connections(client, user.id)
    except errors.APIError:
        # Degrade to "Status unavailable" rather than showing healthy
        # connections as "Not connected" while campus is unreachable.
        connections = None
        flask.flash(
            "Could not load your connection status from Campus."
            " Try again in a moment.",
            "warning",
        )

    cards = [
        integrations.build_card(
            entry,
            integrations.find_connection(connections or [], entry),
        )
        for entry in registry
    ]
    if connections is None:
        cards = [integrations.mark_unavailable(card) for card in cards]

    return flask.render_template(
        "integrations.html", connections=cards, csrf_token=_csrf_token())


def _registry_entry(slug: str) -> Integration:
    """Resolve a slug against the live integration registry.

    Unknown slugs are 404 (nothing here manages them); a campus
    outage raises and the caller degrades with a flash, not a 500.
    """
    try:
        return integrations.registry_entry(
            integrations.fetch_registry(client), slug)
    except LookupError:
        flask.abort(404)


def _connectable_entry(slug: str) -> Integration:
    """The registry entry for slug; 404 unless it is connectable (#70)."""
    entry = _registry_entry(slug)
    if not entry.connectable:
        # Only connectable integrations manage grants here.
        flask.abort(404)
    return entry


@app.post("/integrations/<slug>/disconnect")
@login_manager.login_required
def post_integration_disconnect(slug: str):
    """Disconnect an integration grant.

    campus.auth deletes the stored credential and token records and
    emits its own audit event; profile adds nothing. 404 (nothing was
    connected) is idempotent success, not an error (#25).
    """
    user: User = flask.g.user

    # CSRF (#61): the form echoes a session-bound token; a request
    # without a matching pair was not initiated by this app.
    expected = flask.session.get(CSRF_SESSION_KEY, "")
    received = flask.request.form.get("csrf_token", "")
    if (
            not expected
            or not received
            or not secrets.compare_digest(
                received.encode(), expected.encode())
    ):
        flask.abort(400)

    try:
        entry = _connectable_entry(slug)
    except errors.APIError:
        flask.flash(
            "Could not reach Campus. Try again in a moment.",
            "warning",
        )
        return flask.redirect(flask.url_for("get_integrations_page"))

    try:
        disconnected = integrations.disconnect(client, entry, user.id)
    except errors.APIError:
        flask.flash(
            f"Could not disconnect {entry.title}."
            " Try again in a moment.",
            "warning",
        )
        return flask.redirect(flask.url_for("get_integrations_page"))

    if disconnected:
        flask.flash(f"{entry.title} disconnected", "success")
    else:
        flask.flash(f"{entry.title} was not connected", "info")
    return flask.redirect(flask.url_for("get_integrations_page"))


# Single-use nonce for a connect flow: it rides to campus.auth inside
# the target URL and must ride back on the callback. Binding it to the
# profile session, one key per slug, means only a redirect this app
# initiated can mark that integration connected.
def connect_state_key(slug: str) -> str:
    return f"{slug}_connect_state"


@app.get("/integrations/<slug>/connect")
@login_manager.login_required
def get_integration_connect(slug: str):
    """Start the campus.auth connect flow for a connectable
    integration (#70).

    The flow is generic: the nonce handshake and the registry-sourced
    authorize path (#25) serve any integration campus.auth marks
    connectable, so a newly connectable one needs no profile change.
    Its tokens are stored campus-side only; profile just walks the
    user through provider consent (forced campus-side) and back.
    """
    try:
        entry = _connectable_entry(slug)
    except errors.APIError:
        flask.flash(
            "Could not reach Campus. Try again in a moment.",
            "warning",
        )
        return flask.redirect(flask.url_for("get_integrations_page"))

    nonce = secrets.token_urlsafe()
    flask.session[connect_state_key(slug)] = nonce
    callback_url = campus_url.full_url_for(
        "get_integration_connect_callback", slug=slug, connect_state=nonce
    )
    return flask.redirect(
        integrations.authorize_url(client, entry, callback_url))


@app.get("/integrations/<slug>/callback")
@login_manager.login_required
def get_integration_connect_callback(slug: str):
    """Land back from a connect flow (#70).

    campus.auth redirects to the target with its query params intact,
    so a genuine callback echoes this session's per-slug nonce. The
    failure paths (stale campus session, identity mismatch, consent
    denial) error on campus.auth and never reach this callback; a
    missing, stale or mismatching nonce is treated the same way --
    not connected, never as success.
    """
    try:
        entry = _connectable_entry(slug)
    except errors.APIError:
        # Degrade on the way back too: warning flash, nonce left in
        # place, never a 500 and never a false "connected".
        flask.flash(
            "Could not reach Campus to confirm the connection."
            " Try Connect again in a moment.",
            "warning",
        )
        return flask.redirect(flask.url_for("get_integrations_page"))

    expected = flask.session.pop(connect_state_key(slug), None)
    received = flask.request.args.get("connect_state")
    if (
            not expected
            or not received
            or not secrets.compare_digest(
                received.encode(), expected.encode())
    ):
        flask.flash(
            f"{entry.title} was not connected. Try Connect again; if"
            " Campus asked you to sign in during the flow, sign in to"
            " Campus Profile once more first.",
            "warning",
        )
        return flask.redirect(flask.url_for("get_integrations_page"))

    flask.flash(f"{entry.title} connected", "success")
    return flask.redirect(flask.url_for("get_integrations_page"))


# Origin-shape aliases (#87): the canonical rules above are
# root-first — behind the gateway PrefixFix strips /profile into
# SCRIPT_NAME, so the canonical shapes answer the gateway's
# /profile/* dispatch and url_for emits namespace-ful URLs there.
# The literal /profile/* shapes live on as redirects so stale links,
# bookmarks, and origin-domain surfaces keep working; the POST alias
# preserves the method (307) so disconnect form posts survive the hop,
# and the callback alias carries the query (nonce, code) through.

@app.get("/profile")
@app.get("/profile/")
def profile_page_alias():
    return flask.redirect(flask.url_for("get_profile_page"))

@app.get("/profile/integrations")
def integrations_alias():
    return flask.redirect(flask.url_for("get_integrations_page"))

@app.post("/profile/integrations/<slug>/disconnect")
def post_integration_disconnect_alias(slug: str):
    return flask.redirect(flask.url_for(
        "post_integration_disconnect", slug=slug), 307)

@app.get("/profile/integrations/<slug>/connect")
def get_integration_connect_alias(slug: str):
    return flask.redirect(flask.url_for(
        "get_integration_connect", slug=slug))

@app.get("/profile/integrations/<slug>/callback")
def get_integration_connect_callback_alias(slug: str):
    return flask.redirect(flask.url_for(
        "get_integration_connect_callback", slug=slug,
        **flask.request.args))


if __name__ == '__main__':
    debug()
    app.run(host="0.0.0.0", port=5000)

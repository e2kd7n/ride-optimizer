"""Flask application factory.

Usage::

    from app.factory import create_app
    app = create_app()
"""

from src.secure_logger import SecureLogger
import os
import secrets
from datetime import timedelta
from pathlib import Path

from flask import Flask, g
from flask_wtf.csrf import CSRFProtect

from app.extensions import limiter

logger = SecureLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _load_or_create_secret_key() -> str:
    """Return a stable SECRET_KEY; generate and persist one on first run."""
    if key := os.getenv('FLASK_SECRET_KEY'):
        return key
    key_file = Path('config/secret_key')
    if key_file.exists():
        return key_file.read_text().strip()
    key = secrets.token_hex(32)
    key_file.parent.mkdir(exist_ok=True)
    # Create with 0600 from the start: write_text()+chmod() left the key
    # readable under the default umask for a moment.
    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as fh:
        fh.write(key)
    return key


# ---------------------------------------------------------------------------
# Public factory
# ---------------------------------------------------------------------------


def create_app(config_overrides: dict | None = None) -> Flask:
    """Create and configure the Flask application.

    Args:
        config_overrides: Optional dict of Flask config values to override
            the defaults (useful for testing).

    Returns:
        Configured :class:`~flask.Flask` instance with ``app.container``
        set to a :class:`~app.container.ServiceContainer`.
    """
    app = Flask(__name__, static_folder='../static', static_url_path='', template_folder='../templates')

    # --- reverse proxy ---
    # In production the app is only reachable through the pi4 Caddy front door
    # (the container publishes on 127.0.0.1 only). Without ProxyFix every
    # client looked like 127.0.0.1, so each per-IP rate limit was one bucket
    # shared by everyone, request.is_secure was always False (no HSTS) and
    # external URLs were built as http://. Trust exactly that one hop; set
    # PROXY_FIX_HOPS=0 when running without a proxy in front.
    try:
        proxy_hops = int(os.getenv('PROXY_FIX_HOPS', '1'))
    except ValueError:
        proxy_hops = 1
    if proxy_hops > 0:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxy_hops, x_proto=proxy_hops)

    # --- core config ---
    # Load and validate config/config.yaml now (#687): an unknown or mistyped
    # key stops startup here with a message naming it, rather than on
    # whichever request first reads the config.
    from src.config_manager import ConfigManager
    ConfigManager.get_instance()

    app.config['JSON_SORT_KEYS'] = False
    app.config['SECRET_KEY'] = _load_or_create_secret_key()
    app.config.update(
        SESSION_COOKIE_SECURE=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        PERMANENT_SESSION_LIFETIME=timedelta(hours=24),
    )
    if config_overrides:
        app.config.update(config_overrides)

    # --- extensions ---

    @app.before_request
    def _sync_csrf_enabled_with_testing():
        # Test fixtures toggle app.config['TESTING'] on the shared app
        # singleton after creation, so keep CSRF enforcement in sync with it
        # dynamically instead of baking a static value in at app-creation time.
        app.config['WTF_CSRF_ENABLED'] = not app.testing

    @app.before_request
    def _generate_csp_nonce():
        # A fresh per-request nonce, exposed to Jinja as csp_nonce() and
        # matched into the CSP header in _register_after_request. Lets
        # index.html authorize one small nonced inline script (which stashes
        # the nonce for commute.js) without reopening script-src's
        # 'unsafe-inline' — #475 follow-up for the commute-map iframe.
        g.csp_nonce = secrets.token_urlsafe(16)

    app.jinja_env.globals['csp_nonce'] = lambda: g.csp_nonce

    csrf = CSRFProtect(app)
    limiter.init_app(app)
    app.extensions['csrf'] = csrf

    # --- service container ---
    from app.container import ServiceContainer
    app.container = ServiceContainer()  # type: ignore[attr-defined]

    @app.before_request
    def _pick_up_new_analysis_results():
        # The analysis runs in its own process (#657); when one finishes,
        # load its results here. Throttled to a stat every few seconds.
        app.container.analysis_results.maybe_check()

    @app.route('/healthz')
    @limiter.exempt
    def healthz():
        # Liveness only: answers while the services are still loading, so the
        # container healthcheck never waits on (or triggers) the multi-minute
        # cache load (#658). Data freshness is /api/status.
        return {'status': 'ok', 'ready': app.container.is_initialised}

    # --- blueprints ---
    _register_blueprints(app)

    # --- error handlers ---
    _register_error_handlers(app)

    # --- security headers ---
    _register_after_request(app)
    _register_static_caching(app)

    return app


def _register_static_caching(app: Flask) -> None:
    """Content-hash asset versioning and long-lived caching (#660).

    Templates write {{ asset_url('/js/x.js') }} → /js/x.js?v=<hash>. A static
    response whose ?v= matches the file's *current* hash is cacheable for a
    year; anything else (unversioned, stale or hand-written ?v=N) keeps
    Flask's revalidate-on-use default, so no copy can get pinned.
    """
    from flask import request as _req
    from app import assets

    static_dir = os.path.join(os.path.dirname(app.root_path), 'static')
    app.jinja_env.globals['asset_url'] = lambda p: assets.asset_url(static_dir, p)

    @app.after_request
    def _cache_versioned_assets(response):
        if (_req.endpoint in ('static', 'serve_static') and response.status_code == 200
                and assets.is_current_version(static_dir, _req.path, _req.args.get('v'))):
            response.cache_control.no_cache = None
            response.cache_control.public = True
            response.cache_control.max_age = assets.IMMUTABLE_MAX_AGE
            response.cache_control.immutable = True
        return response


def _register_blueprints(app: Flask) -> None:
    """Register all blueprints with the application."""
    from app.api import maps_api
    from app.api.weather_bp import bp as weather_bp
    from app.api.commute_bp import bp as commute_bp
    from app.api.routes_bp import bp as routes_bp
    from app.api.planner_bp import bp as planner_bp
    from app.api.strava_bp import bp as strava_bp
    from app.api.integrations_bp import bp as integrations_bp
    from app.api.data_bp import bp as data_bp
    from app.api.stats_bp import bp as stats_bp
    from app.api.core_bp import bp as core_bp
    from app.api.chat_bp import bp as chat_bp
    from app.api.cleanup_bp import bp as cleanup_bp

    app.register_blueprint(maps_api.bp)

    # Page routes (Jinja-rendered; nav/bottom-nav/theme-init live in
    # templates/partials/ so they're not duplicated across pages — #470)
    from flask import render_template, send_from_directory

    @app.context_processor
    def _inject_repo_url():
        """Expose PROJECT_REPO_URL (Documentation / Report Issue / User Guide
        links) to templates. Empty string hides those links."""
        return {'repo_url': (os.environ.get('PROJECT_REPO_URL') or '').rstrip('/')}

    @app.route('/')
    @app.route('/index.html')
    def index():
        return render_template('index.html', active_page='home')

    @app.route('/routes.html')
    def routes_page():
        return render_template('routes.html', active_page='routes')

    @app.route('/weather.html')
    def weather_page():
        return render_template('weather.html', active_page='weather')

    @app.route('/reports.html')
    def reports_page():
        return render_template('reports.html', active_page='reports')

    @app.route('/settings.html')
    def settings_page():
        return render_template('settings.html', active_page='settings')

    @app.route('/explore.html')
    def explore_page():
        return render_template('explore.html', active_page='explore')

    @app.route('/route-detail.html')
    def route_detail_page():
        return render_template('route-detail.html', active_page='routes')

    @app.route('/compare.html')
    def compare_page():
        return render_template('compare.html', active_page='routes')

    @app.route('/cleanup.html')
    def cleanup_page():
        return render_template('cleanup.html', active_page='cleanup')

    # Everything else (JS/CSS/images, and the remaining standalone static
    # pages: setup.html, commute.html) is served as a plain static file —
    # by Flask's own 'static' endpoint (static_url_path=''), which is
    # registered first; this route is the fallback. Cache lifetimes for both
    # are set in _register_static_caching (#660).
    @app.route('/<path:path>')
    def serve_static(path):
        return send_from_directory('../static', path)

    app.register_blueprint(weather_bp)
    app.register_blueprint(commute_bp)
    app.register_blueprint(routes_bp)
    app.register_blueprint(planner_bp)
    app.register_blueprint(strava_bp)
    app.register_blueprint(integrations_bp)
    app.register_blueprint(data_bp)
    app.register_blueprint(stats_bp)
    app.register_blueprint(core_bp)
    app.register_blueprint(chat_bp)
    app.register_blueprint(cleanup_bp)


def _register_error_handlers(app: Flask) -> None:
    """Register global error handlers."""
    from flask import jsonify
    from flask_wtf.csrf import CSRFError

    @app.errorhandler(404)
    def not_found(error):
        return jsonify({'status': 'error', 'message': 'Resource not found'}), 404

    @app.errorhandler(500)
    def internal_error(error):
        logger.error('Internal server error: %s', error)
        return jsonify({'status': 'error', 'message': 'Internal server error'}), 500

    @app.errorhandler(CSRFError)
    def csrf_error(error):
        # Without this, Flask-WTF's default handler returns a plain HTML
        # error page (not JSON) with the real reason (e.g. "The CSRF
        # session token is missing.") — api-client.js's fetch() wrapper
        # tries response.json() on every non-ok response and silently
        # swallows the resulting parse failure, so the actual reason never
        # reaches the user or the console; they just see the generic
        # "Invalid request. Please check your input." fallback for what's
        # often a stale-token hiccup a fresh /api/csrf-token fetch would fix.
        logger.warning('CSRF validation failed: %s', error.description)
        return jsonify({'status': 'error', 'message': error.description}), 400


def _register_after_request(app: Flask) -> None:
    """Add security headers to all responses."""
    from flask import request as _request
    from app.jobs.job_state import release_unstarted_claims

    # #664: a job claimed by this request but never handed to its background
    # thread (an exception, or an early return) goes back to its previous
    # state instead of staying "running" until restart.
    app.teardown_request(release_unstarted_claims)

    @app.after_request
    def set_security_headers(response):
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['X-XSS-Protection'] = '1; mode=block'
        response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; "
            # No inline <script>/onclick="" or inline style="" left anywhere
            # in code we author (#470, #475) — script-src and style-src(-elem)
            # both drop 'unsafe-inline'. The remaining data-driven "inline
            # style" cases (chart bars, route/legend colors, comfort scores)
            # were rewritten as either a small fixed set of CSS classes (see
            # the "#475: drop CSP style-src 'unsafe-inline'" section of
            # main.css) or CSSOM property assignment (element.style.x = ...),
            # which CSP does not restrict.
            # code.jquery.com/cdnjs are pulled in by Folium's default map
            # template (rendered server-side, loaded into the commute map
            # iframe below) — not used anywhere else. The 'nonce-...' value
            # is this request's g.csp_nonce (see before_request above):
            # index.html embeds one small nonced <script> that stashes the
            # nonce on window; commute.js passes it to /api/commute/map, which
            # stamps it onto every real <script> AND <style> tag in the Folium
            # HTML (#681; commute.js also nonces its own error-page <style>
            # block) before commute.js builds the blob: iframe —
            # the blob document inherits index.html's CSP (same nonce, same
            # request), so those tags validate without reopening
            # 'unsafe-inline' for the whole app.
            f"script-src 'self' 'nonce-{g.csp_nonce}' https://cdn.jsdelivr.net https://unpkg.com https://code.jquery.com https://cdnjs.cloudflare.com; "
            f"style-src 'self' 'nonce-{g.csp_nonce}' https://cdn.jsdelivr.net https://unpkg.com https://cdnjs.cloudflare.com https://netdna.bootstrapcdn.com; "
            # style-src-attr overrides style-src for the style="" HTML
            # attribute specifically (CSP3) and is intentionally left at
            # 'unsafe-inline': the commute-map iframe bundles Folium's
            # default jQuery + leaflet.awesome-markers + bootstrap-glyphicons
            # assets, which build style="" attributes at *runtime* (e.g.
            # marker-icon coloring) — code we don't author and can't stamp a
            # nonce onto (nonces/hashes don't apply to style attributes at
            # all per the CSP3 spec). style-src-elem (our own <style> blocks,
            # all 4 of them — 3 in Folium's template, 1 in commute.js's
            # error page — are nonce-stamped) stays on the strict style-src
            # value above, so arbitrary <style> block injection is still
            # blocked; only attribute-level styling is relaxed, and only for
            # this one iframe's third-party bundle.
            "style-src-attr 'unsafe-inline'; "
            "img-src 'self' data: https: blob:; "
            # commute.js loads the server-rendered Folium map into an
            # <iframe> via a blob: URL (no frame-src fell back to
            # default-src 'self', which silently broke the map entirely).
            "frame-src 'self' blob:; "
            "font-src 'self' https://cdn.jsdelivr.net https://netdna.bootstrapcdn.com; "
            "connect-src 'self'; "
            "frame-ancestors 'none'"
        )
        if _request.is_secure:
            response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
        return response

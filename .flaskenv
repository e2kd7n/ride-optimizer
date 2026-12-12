# Read only by the `flask` CLI (e.g. `flask run`, `flask routes`); `python
# launch.py`, wsgi.py and gunicorn ignore this file.
#
# Debug stays off: the Werkzeug debugger runs arbitrary code for anyone who can
# reach it. Turn it on for one session only, on loopback:
#   flask --debug run
# The Flask secret key comes from FLASK_SECRET_KEY or config/secret_key, never
# from here (security audit 2026-12-11, L4).

FLASK_APP=wsgi.py
FLASK_DEBUG=0
FLASK_RUN_HOST=127.0.0.1
FLASK_RUN_PORT=8083

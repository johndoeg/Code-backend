from flask import jsonify, request

CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "XMLHttpRequest"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
CSRF_EXEMPT_PATHS: set[str] = set()

def register_csrf_guard(app):
    @app.before_request
    def require_ajax_header():
        if request.method not in UNSAFE_METHODS:
            return None
        if request.path in CSRF_EXEMPT_PATHS:
            return None
        if request.headers.get(CSRF_HEADER) != CSRF_VALUE:
            return jsonify({"message": "Request rejected."}), 403
        return None
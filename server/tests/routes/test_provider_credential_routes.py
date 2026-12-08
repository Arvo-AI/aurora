from flask import Flask

from routes.user_preferences import user_preferences_bp


def test_preferences_cannot_export_provider_credentials():
    app = Flask(__name__)
    app.register_blueprint(user_preferences_bp)
    rules = {r.rule for r in app.url_map.iter_rules() if "GET" in r.methods}
    assert "/api/user-preferences" in rules
    assert "/api/credentials/<provider>" not in rules

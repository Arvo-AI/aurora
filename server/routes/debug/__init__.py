from .debug_routes import debug_util_bp as bp


def register_debug_routes(app, environment):
    if environment == "dev":
        app.register_blueprint(bp)

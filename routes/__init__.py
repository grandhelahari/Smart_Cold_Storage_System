def register_blueprints(app):
    from routes.auth import bp as auth
    from routes.core import bp as core
    from routes.insights import bp as insights
    from routes.ml import bp as ml
    from routes.monitoring import bp as monitoring
    from routes.qr import bp as qr
    from routes.settings import bp as settings
    from routes.simulation import bp as simulation
    for b in (auth, core, monitoring, simulation, ml, insights, qr, settings):
        app.register_blueprint(b)

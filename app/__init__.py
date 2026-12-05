# -*- coding: utf-8 -*-
"""Flask 应用工厂。"""

from __future__ import annotations

import os

from flask import Flask

from . import db


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    app.config["DB_PATH"] = db_path or os.environ.get(
        "ARCHIVE_DB_PATH", "/data/archive.db"
    )

    directory = os.path.dirname(os.path.abspath(app.config["DB_PATH"]))
    os.makedirs(directory, exist_ok=True)

    with db.get_db(app.config["DB_PATH"]) as conn:
        db.init_db(conn)

    from .routes import bp
    app.register_blueprint(bp)

    @app.template_filter("yesno")
    def yesno(value: bool) -> str:
        return "是" if value else "否"

    return app

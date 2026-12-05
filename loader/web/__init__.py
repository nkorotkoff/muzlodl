"""Web UI for music-loader (Flask app).

`create_app` is imported lazily: importing the package (for `db`, from the
CLI or from tests) must not start the app's background threads — those
resume interrupted download jobs and would run a second scheduler inside
every short-lived command.
"""
from . import db  # noqa: F401


def create_app(*args, **kwargs):
    from .app import create_app as _create_app

    return _create_app(*args, **kwargs)


__all__ = ["create_app", "db"]

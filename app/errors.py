from flask import current_app, jsonify
from sqlalchemy.exc import DBAPIError
from werkzeug.exceptions import HTTPException

from .extensions import db


class ApiError(Exception):
    def __init__(self, error, detail=None, status=400):
        self.error = error
        self.detail = detail or error
        self.status = status


def entero(valor, campo, *, por_defecto=None):
    """Convierte a entero un dato recibido; si no se puede, responde 400 en lugar de un error 500."""
    if valor in (None, "") and por_defecto is not None:
        return por_defecto
    try:
        return int(valor)
    except (TypeError, ValueError):
        raise ApiError("datos_invalidos", f"El campo {campo} debe ser un número entero.", 400)


def mensaje_de_trigger(error):
    """(código, mensaje) si el error lo lanzó un trigger con SQLSTATE P0001; si no, None."""
    orig = getattr(error, "orig", None)
    if getattr(orig, "sqlstate", None) != "P0001":
        return None
    diag = getattr(orig, "diag", None)
    mensaje = getattr(diag, "message_primary", None) or str(orig).splitlines()[0]
    codigo = getattr(diag, "message_hint", None) or "regla_de_negocio"
    return codigo, mensaje


def register_error_handlers(app):
    @app.errorhandler(ApiError)
    def api_error(error):
        db.session.rollback()  # nada de un intento fallido queda a medio aplicar
        return jsonify(error=error.error, detail=error.detail), error.status

    @app.errorhandler(404)
    def not_found(_):
        return jsonify(error="recurso_no_encontrado", detail="La ruta o recurso solicitado no existe."), 404

    @app.errorhandler(413)
    def too_large(_):
        return jsonify(error="archivo_muy_grande", detail="El archivo supera el tamaño permitido (5 MB)."), 413

    @app.errorhandler(405)
    def method_not_allowed(_):
        return jsonify(error="metodo_no_permitido", detail="El método HTTP no está permitido para este recurso."), 405

    @app.errorhandler(422)
    def invalid_token(_):
        return jsonify(error="token_invalido", detail="El token de autenticación no es válido."), 401

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(error="error_http", detail=error.description), error.code

    @app.errorhandler(DBAPIError)
    def regla_de_base_de_datos(error):
        """Un trigger de PostgreSQL rechazó la operación (RAISE EXCEPTION ... USING ERRCODE 'P0001'):
        se muestra su mensaje al usuario en lugar de un error interno."""
        db.session.rollback()
        regla = mensaje_de_trigger(error)
        if regla:
            codigo, mensaje = regla
            return jsonify(error=codigo, detail=mensaje), 409
        current_app.logger.exception("Error de base de datos: %s", error)
        return jsonify(error="error_interno", detail="Ocurrió un error interno. Intente nuevamente."), 500

    @app.errorhandler(Exception)
    def unexpected_error(error):
        db.session.rollback()
        current_app.logger.exception("Error no controlado: %s", error)
        return jsonify(error="error_interno", detail="Ocurrió un error interno. Intente nuevamente."), 500

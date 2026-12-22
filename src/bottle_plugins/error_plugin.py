from bottle import HTTPError, response
import logging

import log_redact


def error_plugin(callback):
    """
    Bottle plugin to handle exceptions
    https://stackoverflow.com/a/32764250
    """

    def wrapper(*args, **kwargs):
        try:
            actual_response = callback(*args, **kwargs)
        except HTTPError:
            # Preserve Bottle's status for invalid JSON and oversized bodies.
            raise
        except Exception as e:
            message = log_redact.redact_text(str(e))
            logging.error("%s", message)
            actual_response = {"error": message}
            response.status = 500
        return actual_response

    return wrapper

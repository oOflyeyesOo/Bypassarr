from bottle import response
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
        except Exception as e:
            # The response keeps the raw message (FlareSolverr contract);
            # only the log line is scrubbed of URLs and inline secrets.
            logging.error("%s", log_redact.redact_text(str(e)))
            actual_response = {
                "error": str(e)
            }
            response.status = 500
        return actual_response

    return wrapper

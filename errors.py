import re

# Only a clear backend API error counts as a connection issue. Broader word
# matching (timeout, network, connection, ...) stopped the loop on model
# replies and task outputs that merely mentioned those words.
API_ERROR_RE = re.compile(r"API error \([^)\n]+\):", re.IGNORECASE)


class TaskFailure(Exception):
    pass


class ConnectionFailure(TaskFailure):
    pass


class TaskRejected(TaskFailure):
    pass


class SpecFix(TaskFailure):
    pass


def is_connection_error(error):
    if isinstance(error, (ConnectionError, ConnectionFailure)):
        return True
    return bool(API_ERROR_RE.search(str(error)))

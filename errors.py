import re

CONNECTION_ERROR_RE = re.compile(
    r"connection|"
    r"connect (?:error|refused|reset|closed|aborted|timed out)|"
    r"could not connect|unable to connect|failed to connect|"
    r"network|socket|"
    r"econn[a-z]+|enotfound|eai_again|ehostunreach|enetunreach|etimedout|epipe|"
    r"getaddrinfo|could not resolve host|name or service not known|no such host|"
    r"temporary failure in name resolution|"
    r"fetch failed|unreachable|timed out|timeout|"
    r"bad gateway|gateway timeout|service unavailable|internal server error|"
    r"too many requests|rate limit|broken pipe|"
    r"tls handshake|ssl error|certificate verify failed",
    re.IGNORECASE,
)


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
    return bool(CONNECTION_ERROR_RE.search(str(error)))

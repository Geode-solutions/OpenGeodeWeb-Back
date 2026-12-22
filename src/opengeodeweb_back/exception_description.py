from __future__ import annotations

# Third party imports
import opengeode as og


def exception_description(exception: BaseException) -> str:
    description = str(exception) or type(exception).__name__
    # The reason of a C++ error may only be in the errors that caused it
    cause = exception.__cause__
    while isinstance(cause, og.OpenGeodeError):
        message = str(cause)
        if message not in description:
            description = f"{description}: {message}"
        cause = cause.__cause__
    return description

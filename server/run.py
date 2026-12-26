"""Start a single worker on loopback. Supply the same key to your clients."""
import getpass
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn

from app.config import Settings
from app.main import create_app


def can_prompt():
    """Only ask for a secret on an interactive input stream."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if sys.platform != "win32":
            return True
        # NUL also passes isatty() on Windows. Check for a console input buffer.
        # getpass falls back to echoed input if sys.stdin was replaced.
        if sys.stdin is not sys.__stdin__:
            return False
        import ctypes
        import msvcrt
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
        count = ctypes.c_ulong()
        return bool(ctypes.windll.kernel32.GetNumberOfConsoleInputEvents(handle, ctypes.byref(count)))
    except (OSError, ValueError):
        return False


def main():
    key = os.environ.pop("CCI_API_KEY", "")
    if not key and can_prompt():
        key = getpass.getpass("Gateway key: ")
    try:
        service = create_app(Settings(api_key=key))
    except ValueError as error:
        sys.exit(str(error))
    uvicorn.run(service, host="127.0.0.1", port=8787, workers=1, access_log=False,
                proxy_headers=False, ws="none", limit_concurrency=16)


if __name__ == "__main__":
    main()

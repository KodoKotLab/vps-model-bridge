"""Start a single worker on loopback. Supply the same key to your clients."""
import getpass
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn

from app.config import Settings
from app.main import create_app


def main():
    key = os.environ.pop("CCI_API_KEY", "")
    if not key and sys.stdin.isatty():
        key = getpass.getpass("Gateway key: ")
    try:
        service = create_app(Settings(api_key=key))
    except ValueError as error:
        sys.exit(str(error))
    uvicorn.run(service, host="127.0.0.1", port=8787, workers=1, access_log=False,
                proxy_headers=False, ws="none", limit_concurrency=16)


if __name__ == "__main__":
    main()

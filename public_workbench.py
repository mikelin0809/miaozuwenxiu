"""Temporary HTTPS ingress for the established, loopback-only workbench tunnel."""
import os
from pathlib import Path
import re
import sys

import uvicorn
from starlette.middleware.gzip import GZipMiddleware

project = Path("D:/userdata/Desktop/pattern-workbench")
sys.path.insert(0, str(project))
from server import create_app


def public_app(host):
    if not re.fullmatch(r"[a-z0-9-]+\.(?:app\.lhr\.life|serveousercontent\.com)", host):
        raise ValueError("Unexpected tunnel host")
    app = GZipMiddleware(create_app(), minimum_size=900)

    async def gateway(scope, receive, send):
        if scope["type"] == "http":
            # The provider rewrites Host. Only the pre-registered public origin
            # is canonical here. Ignore incoming forwarded-host claims.
            headers = [(key, value) for key, value in scope["headers"] if key != b"host"]
            scope = dict(scope, scheme="https", headers=headers + [(b"host", host.encode("ascii"))])
        await app(scope, receive, send)

    return gateway


if __name__ == "__main__":
    os.environ["PATTERN_SECURE_COOKIE"] = "1"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 18765
    uvicorn.run(public_app(sys.argv[1]), host="127.0.0.1", port=port,
                limit_concurrency=40, forwarded_allow_ips="127.0.0.1")

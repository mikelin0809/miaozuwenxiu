import os
from pathlib import Path

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", interpolate=False)


def public_access_enabled():
    return os.getenv("PATTERN_PUBLIC_ACCESS", "0").lower() in {"1", "true", "yes"}


def data_dir():
    return (ROOT / os.getenv("PATTERN_DATA_DIR", "data")).resolve()


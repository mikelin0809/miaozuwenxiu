"""ASGI entry point for the Vercel FastAPI runtime."""
from server import create_app

app = create_app()

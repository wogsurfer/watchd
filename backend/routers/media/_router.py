"""The one router every media module registers on. FastAPI matches routes
in registration order, so routers/media/__init__.py imports the modules in
the order the old single file declared them (the catch-all paths last)."""
from fastapi import APIRouter

router = APIRouter()

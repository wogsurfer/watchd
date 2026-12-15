"""The one router every routers.shows module registers on. FastAPI matches routes
in registration order, so routers/shows/__init__.py imports the modules in
the order the old single file declared them."""
from fastapi import APIRouter

router = APIRouter()

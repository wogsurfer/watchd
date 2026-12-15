"""Show endpoints (/shows/...), split by area.

Every module registers its routes on the shared router in _router.py, and
FastAPI matches routes in registration order; the imports below follow the
old single file's order. Helpers other code imports from routers.shows are
re-exported here.
"""
from routers.shows._router import router  # noqa: F401  (main.py includes it)

from routers.shows import (  # noqa: F401  (imported for their routes)
    library,
    episode_order,
    progress,
    details,
    seasons,
    refresh,
    tvdb_awards,
    tvdb,
    charts,
)

from routers.shows.common import (  # noqa: F401  (imported from here elsewhere)
    get_user_tvdb_key,
)
from routers.shows.tvdb_awards import (  # noqa: F401  (imported from here elsewhere)
    _name_award_nominees,
)

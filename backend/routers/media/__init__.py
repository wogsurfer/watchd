"""Media endpoints (/media/...), split by area.

Every module registers its routes on the shared router in _router.py, and
FastAPI matches routes in registration order. Importing a module registers
its routes, so the import order below is the matching order: it follows the
old single file, with the catch-all paths (details, pick, images) last.

The helpers other modules import from routers.media are re-exported here.
"""
from routers.media._router import router  # noqa: F401  (main.py includes it)

from routers.media import (  # noqa: F401  (imported for their routes)
    library,
    trending,
    people,
    explore,
    collect,
    arr_requests,
    refresh,
    playback,
    local,
    details,
    pick,
    images,
)

from routers.media.common import (  # noqa: F401  (imported from here elsewhere)
    _effective_radarr,
    _effective_sonarr,
    _extract_show_content_rating,
    _get_global_settings,
    _shared_settings,
    check_tmdb_key,
    enrich_with_state,
    format_media,
    get_user_tmdb_key,
    without_hidden_seasons,
)
from routers.media.refresh import (  # noqa: F401  (imported from here elsewhere)
    get_where_to_watch,
    refresh_technical_data,
)

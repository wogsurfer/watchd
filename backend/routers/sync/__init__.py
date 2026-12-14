"""Media-server sync (/sync/...), split by area.

Every module registers its routes on the shared router in _router.py, and
FastAPI matches routes in registration order; the imports below follow the
old single file's order. Helpers other code imports from routers.sync are
re-exported here.
"""
from routers.sync._router import router  # noqa: F401  (main.py includes it)

from routers.sync import (  # noqa: F401  (imported for their routes)
    connections,
    push,
    jobs,
    overrides,
    show_matching,
    movie_matching,
)

from routers.sync.common import (  # noqa: F401  (imported from here elsewhere)
    SyncCancelled,
    _get_effective_tmdb_key,
    _latest_watched_at,
    _raise_if_cancelled,
    _resolve_tmdb_season_ids,
    _select_in_chunks,
    batch_enrich_items,
)
from routers.sync.nuvio_push import (  # noqa: F401  (imported from here elsewhere)
    _ensure_nuvio_imdb_ids,
    _nuvio_watched_item,
)
from routers.sync.fan_out import (  # noqa: F401  (imported from here elsewhere)
    _fan_out_changes_to_other_connections,
)
from routers.sync.jellyfin_emby import (  # noqa: F401  (imported from here elsewhere)
    run_emby_sync,
    run_jellyfin_sync,
)
from routers.sync.plex_sync import (  # noqa: F401  (imported from here elsewhere)
    run_plex_sync,
)
from routers.sync.nuvio_pull import (  # noqa: F401  (imported from here elsewhere)
    run_nuvio_sync,
)
from routers.sync.push import (  # noqa: F401  (imported from here elsewhere)
    _run_full_push,
)

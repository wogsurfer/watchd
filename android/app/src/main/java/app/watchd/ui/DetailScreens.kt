package app.watchd.ui

import kotlinx.serialization.Serializable
import kotlin.math.roundToInt
import androidx.compose.material.icons.filled.StarBorder
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Bookmark
import androidx.compose.material.icons.filled.BookmarkBorder
import androidx.compose.material.icons.filled.Check
import androidx.compose.material.icons.filled.CheckCircle
import androidx.compose.material.icons.filled.Star
import androidx.compose.material.icons.outlined.Circle
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.IconButtonDefaults
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.runtime.Composable
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import app.watchd.data.CanonBadge
import app.watchd.data.MdbScore
import app.watchd.data.MdbScores
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.runtime.produceState
import app.watchd.data.StripEpisode
import app.watchd.data.EpisodeStrip
import app.watchd.data.HeatmapSeason
import app.watchd.data.Disc
import kotlinx.coroutines.launch
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.material3.AlertDialog
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.hapticfeedback.HapticFeedbackType
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalHapticFeedback
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.sp
import app.watchd.data.CollectionPart
import app.watchd.data.Episode
import app.watchd.data.NextUpItem
import app.watchd.data.Person
import app.watchd.data.Show
import app.watchd.data.WatchTarget
import app.watchd.data.WhereToWatch
import androidx.compose.material.icons.filled.PlayArrow
import app.watchd.ui.theme.Watchd
import coil3.compose.AsyncImage
import kotlinx.coroutines.async
import kotlinx.coroutines.coroutineScope
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.format.DateTimeFormatter

private val longDate = DateTimeFormatter.ofPattern("d MMM yyyy")

private fun plural(n: Int, word: String) = "$n $word${if (n == 1) "" else "s"}"

// ------------------------------------------------------------------ film

@Composable
fun MovieScreen(
    tmdbId: Int, onBack: () -> Unit, openMovie: (Int) -> Unit, openPerson: (Int) -> Unit, openDisc: (Int) -> Unit,
    openCanon: (String) -> Unit = {},
) {
    val (state, reload) = rememberLoad(tmdbId, saved("movie-$tmdbId")) { movie(tmdbId) }
    val awards = rememberAwards(tmdbId) { filmAwards(tmdbId).awards }
    val soundtrack = rememberSoundtrack("movie", tmdbId)
    val app = LocalApp.current
    val list = rememberLazyListState()
    // Loaded on their own so the page shows first.
    val scores by produceState<MdbScores?>(null, tmdbId) { value = runCatching { app.api.filmScores(tmdbId) }.getOrNull() }
    val canon by produceState<List<CanonBadge>>(emptyList(), tmdbId) { value = runCatching { app.api.canonFilm(tmdbId) }.getOrDefault(emptyList()) }
    LoadContent(state, reload) { movie ->
        var inLists by remember(movie) { mutableStateOf(movie.inLists) }
        var listsOpen by remember { mutableStateOf(false) }
        val rate = rememberRating(movie.tmdbId, "movie", movie.userRating)
        val openDiscs = rememberDiscOpener(openDisc)
        val target = WatchTarget(movie.tmdbId, "movie", movie.title, runtime = movie.runtime)
        DetailScaffold(movie.title, list, onBack) {
            item {
                DetailHeader(
                    backdrop = movie.backdropPath, poster = movie.posterPath, title = movie.title, year = year(movie.releaseDate),
                    facts = listOfNotNull(movie.runtime?.takeIf { it > 0 }?.let { "${it / 60}h ${it % 60}m" }, movie.ageRating),
                )
            }
            item { RatingsPill(movie.tmdbRating, movie.imdbRating, rate.value, Modifier.padding(start = 16.dp, end = 16.dp, top = 12.dp, bottom = 4.dp), onRate = rate.open) }
            scores?.scores?.takeIf { it.isNotEmpty() }?.let { s -> item { ExtraScores(s) } }
            if (canon.isNotEmpty()) item { CanonBadges(canon, openCanon) }
            val released = listOfNotNull(
                movie.releaseDate?.let { "Released ${formatDate(it)}" },
                movie.productionCountries.mapNotNull { it.name }.takeIf { it.isNotEmpty() }?.joinToString(" • "),
            )
            if (released.isNotEmpty()) {
                item { Text(released.joinToString("   "), color = Watchd.Muted, fontSize = 13.sp, modifier = Modifier.padding(horizontal = 16.dp, vertical = 4.dp)) }
            }
            val money = listOfNotNull(
                movie.budget?.let { "Budget ${money(it)}" },
                movie.revenue?.let { r -> "Box office ${money(r)}" + (movie.budget?.let { b -> " (${"%.1f".format(r.toDouble() / b)}× budget)" } ?: "") },
            )
            if (money.isNotEmpty()) {
                item { Text(money.joinToString("   "), color = Watchd.Muted, fontSize = 13.sp, modifier = Modifier.padding(horizontal = 16.dp, vertical = 2.dp)) }
            }
            item {
                ActionStack(
                    listOfNotNull(
                        // As on the site, Watched opens the plays: add one (a rewatch, or a check-in) or take one off.
                        ActionItem(
                            "Watched", Tone.Red, movie.watched, value = movie.playCount.takeIf { it > 1 }?.let { "$it×" },
                            icon = watchedIcon(movie.watched),
                        ) { app.openWatchSheet(target, reload) },
                        ActionItem("Lists", Tone.Sky, inLists.isNotEmpty(), icon = ListsIcon) { listsOpen = true },
                        ActionItem("Collection", Tone.Purple, movie.inLibrary, icon = CollectionIcon) { openDiscs(movie.discs) },
                        requestItem("movie", movie.tmdbId, movie.requestEnabled, movie.isMonitored, movie.requestStatus, done = movie.inLibrary),
                    ),
                )
            }
            movie.library?.let { item { LibraryTags(it) } }
            if (movie.discs.isNotEmpty()) item { OnDiscChips(movie.discs, openDisc = openDisc) }
            if (movie.watchHistory.isNotEmpty()) item { WatchHistoryList(movie.watchHistory) }
            item { Overview(movie.tagline, movie.overview, movie.genres) }
            item { WhereToWatchRow(movie.whereToWatch, hasDiscs = movie.discs.isNotEmpty()) }
            // The film's own collection, then the whole franchise where TMDB splits it up (the MCU).
            listOfNotNull(movie.collection, movie.franchise).filter { it.parts.size > 1 }.forEach { collection ->
                item { SectionTitle(collection.name ?: "Collection", Modifier.padding(top = 8.dp)) }
                item { CollectionRow(collection.parts, current = movie.tmdbId, openMovie = openMovie) }
            }
            item { AwardsSection(awards) }
            item { CastTabs(movie.cast, emptyList(), openPerson, castTitle = "Top Cast") }
            item { CrewSection(movie.crew, openPerson) }
            item { SoundtrackSection(soundtrack) }
        }
        if (listsOpen) ListsSheet(movie.tmdbId, "movie", movie.title, inLists, onChanged = { inLists = it }) { listsOpen = false }
    }
}

// ------------------------------------------------------------------ show

@Serializable
private data class ShowPage(val show: Show)

@Composable
fun ShowScreen(
    tmdbId: Int, onBack: () -> Unit, openSeason: (Int, Int) -> Unit, openPerson: (Int) -> Unit, openDisc: (Int) -> Unit,
    openEpisode: (Int, Int, Int) -> Unit = { _, _, _ -> },
    openCanon: (String) -> Unit = {},
) {
    val (state, reload) = rememberLoad(tmdbId, saved<ShowPage>("show-$tmdbId")) {
        ShowPage(show(tmdbId))
    }
    val app = LocalApp.current
    val haptics = LocalHapticFeedback.current
    val list = rememberLazyListState()
    val soundtrack = rememberSoundtrack("tv", tmdbId)
    val tvdbId = (state as? Load.Ready)?.value?.show?.tvdbId
    val awards = rememberAwards(tvdbId ?: 0) { tvdbId?.let { showAwards(it, tmdbId).awards } ?: emptyList() }
    // Loaded on its own so the page shows first.
    val strip by produceState<EpisodeStrip?>(null, tmdbId) { value = runCatching { app.api.episodeStrip(tmdbId) }.getOrNull() }
    val canon by produceState<List<CanonBadge>>(emptyList(), tmdbId) { value = runCatching { app.api.canonShow(tmdbId) }.getOrDefault(emptyList()) }
    // The Episode Ratings tab, shown only once there are ratings to show.
    val heatmap by produceState<List<HeatmapSeason>>(emptyList(), tmdbId) {
        value = runCatching { app.api.ratingHeatmap(tmdbId).seasons }.getOrDefault(emptyList())
            .takeIf { s -> s.any { season -> season.episodes.any { it.rating != null } } } ?: emptyList()
    }
    var ratingsTab by remember(tmdbId) { mutableStateOf(false) }
    LoadContent(state, reload) { page ->
        val show = page.show
        // Seasons ticked or unticked here, ahead of the next reload.
        val seasonWatched = remember(show) { mutableStateMapOf<Int, Boolean>() }
        var inLists by remember(show) { mutableStateOf(show.inLists) }
        var listsOpen by remember { mutableStateOf(false) }
        val rate = rememberRating(show.tmdbId, "series", show.userRating)
        val openDiscs = rememberDiscOpener(openDisc, show.title)
        val confirm = rememberConfirm()
        DetailScaffold(show.title, list, onBack) {
            item {
                DetailHeader(
                    backdrop = show.backdropPath, poster = show.posterPath, title = show.title,
                    // "2005–2017" once ended, "2019–" while airing, as on the site.
                    year = year(show.firstAirDate)?.let { start ->
                        val end = year(show.lastAirDate)
                        if (show.status == "Ended" || show.status == "Canceled") if (end == null || end == start) start else "$start–$end" else "$start–"
                    },
                    facts = listOfNotNull(show.networks.firstOrNull()?.name, show.ageRating),
                )
            }
            item { RatingsPill(show.tmdbRating, show.imdbRating, rate.value, Modifier.padding(start = 16.dp, end = 16.dp, top = 12.dp, bottom = 4.dp), onRate = rate.open) }
            if (canon.isNotEmpty()) item { CanonBadges(canon, openCanon) }
            item {
                val all = show.watchPct == 100
                ActionStack(
                    listOfNotNull(
                        ActionItem("Watched", Tone.Red, all, value = "${show.watchPct}%", icon = watchedIcon(all)) {
                            if (all) {
                                confirm("Remove all watch history?", "This will remove all watch events for every episode of this show.") {
                                    app.act("${show.title} unmarked", action = { unwatchShow(show.tmdbId) }, onFail = {}, onDone = reload)
                                }
                            } else {
                                confirm("Mark all episodes as watched?", "This will add a watch event for every episode in your library for this show.") {
                                    app.act("${show.title} marked watched", action = { markShowWatched(show.tmdbId) }, onFail = {}, onDone = reload)
                                }
                            }
                        },
                        ActionItem("Lists", Tone.Sky, inLists.isNotEmpty(), icon = ListsIcon) { listsOpen = true },
                        ActionItem("Collection", Tone.Purple, show.collectionPct > 0, value = "${show.collectionPct}%", icon = CollectionIcon) { openDiscs(show.discs) },
                        requestItem("series", show.tmdbId, show.requestEnabled, show.isMonitored, show.requestStatus, done = show.collectionPct == 100),
                    ),
                )
            }
            if (show.discs.isNotEmpty()) item { OnDiscChips(show.discs, show.title, openDisc) }
            strip?.let { s ->
                val latest = show.seasonsMeta.map { it.seasonNumber }.filter { it > 0 }.maxOrNull()
                item { EpisodeStripRow(s, show.tmdbId, openEpisode, openAll = latest?.let { n -> { openSeason(show.tmdbId, n) } }) }
            }
            item { Overview(show.tagline, show.overview, show.genres) }
            item { WhereToWatchRow(show.whereToWatch, hasDiscs = show.discs.isNotEmpty()) }
            item { SeasonTabs(ratingsTab && heatmap.isNotEmpty(), hasRatings = heatmap.isNotEmpty()) { ratingsTab = it } }
            if (ratingsTab && heatmap.isNotEmpty()) item { RatingHeatmapGrid(heatmap) { s, e -> openEpisode(show.tmdbId, s, e) } }
            else items(show.seasonsMeta.sortedBy { if (it.seasonNumber == 0) Int.MAX_VALUE else it.seasonNumber }, key = { it.seasonNumber }) { season ->
                val seasonState = show.seasonStates[season.seasonNumber.toString()]
                val upcoming = season.episodeCount == 0 || runCatching { LocalDate.parse(season.airDate).isAfter(LocalDate.now()) }.getOrDefault(false)
                val watched = seasonWatched[season.seasonNumber] ?: (seasonState?.watched == true)
                Row(
                    Modifier.fillMaxWidth().clickable { openSeason(show.tmdbId, season.seasonNumber) }.padding(start = 16.dp, top = 8.dp, bottom = 8.dp, end = 4.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(14.dp),
                ) {
                    Poster(season.posterPath ?: show.posterPath, Modifier.width(56.dp))
                    Column(Modifier.weight(1f)) {
                        Text(season.name ?: "Season ${season.seasonNumber}", fontWeight = FontWeight.Bold)
                        Text(
                            if (upcoming) listOfNotNull("Coming soon", season.airDate?.let { formatDate(it) }.takeIf { season.airDate != null }).joinToString(" · ")
                            else listOfNotNull(year(season.airDate), plural(season.episodeCount, "episode")).joinToString(" · "),
                            color = if (upcoming) Watchd.Red else Watchd.Muted, fontSize = 13.sp,
                        )
                        val pct = if (watched) 100 else seasonState?.watchPct ?: 0
                        if (pct > 0) Progress(pct)
                    }
                    if (!upcoming) {
                        WatchedTick(watched) {
                            haptics.performHapticFeedback(HapticFeedbackType.Confirm)
                            seasonWatched[season.seasonNumber] = !watched
                            val name = season.name ?: "Season ${season.seasonNumber}"
                            app.act(
                                if (watched) "$name unmarked" else "$name marked watched",
                                action = { if (watched) unwatchSeason(show.tmdbId, season.seasonNumber) else markSeasonWatched(show.tmdbId, season.seasonNumber) },
                                onFail = { seasonWatched[season.seasonNumber] = watched },
                                undo = { if (watched) markSeasonWatched(show.tmdbId, season.seasonNumber) else unwatchSeason(show.tmdbId, season.seasonNumber) },
                                onUndo = { seasonWatched[season.seasonNumber] = watched },
                            )
                        }
                    }
                }
            }
            item { CastTabs(show.cast, show.guestStars, openPerson, withEpisodes = true) }
            item { CrewSection(show.crew, openPerson, withEpisodes = true) }
            item { AwardsSection(awards) }
            item { SoundtrackSection(soundtrack) }
        }
        if (listsOpen) ListsSheet(show.tmdbId, "series", show.title, inLists, onChanged = { inLists = it }) { listsOpen = false }
    }
}

// ------------------------------------------------------------------ season

@Composable
fun SeasonScreen(
    showTmdbId: Int, seasonNumber: Int, onBack: () -> Unit, openSeason: (Int, Int) -> Unit, openDisc: (Int) -> Unit,
    openEpisode: (Int, Int, Int) -> Unit = { _, _, _ -> },
) {
    val (state, reload) = rememberLoad(showTmdbId to seasonNumber, saved("season-$showTmdbId-$seasonNumber")) { season(showTmdbId, seasonNumber) }
    val app = LocalApp.current
    val haptics = LocalHapticFeedback.current
    val list = rememberLazyListState()
    val scope = rememberCoroutineScope()
    LoadContent(state, reload) { season ->
        val watched = remember(season) { mutableStateMapOf<Int, Boolean>().apply { season.episodes.forEach { put(it.tmdbId, it.watched) } } }
        val aired = season.episodes.filter { !isFuture(it.airDate) }
        val done = aired.count { watched[it.tmdbId] == true }
        val title = season.name ?: "Season $seasonNumber"
        val openDiscs = rememberDiscOpener(openDisc, season.show?.title)
        val confirm = rememberConfirm()
        // The show's seasons, specials aside, to step between.
        val numbers = season.show?.seasonsMeta?.map { it.seasonNumber }?.filter { it > 0 }?.sorted().orEmpty()
        val at = numbers.indexOf(seasonNumber)
        DetailScaffold(title, list, onBack, header = false) {
            item {
                Row(
                    Modifier.statusBarsPadding().padding(start = 16.dp, end = 16.dp, top = 64.dp, bottom = 8.dp),
                    horizontalArrangement = Arrangement.spacedBy(14.dp),
                    verticalAlignment = Alignment.Bottom,
                ) {
                    Poster(season.posterPath, Modifier.width(96.dp))
                    Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        Text(title, style = MaterialTheme.typography.headlineSmall)
                        Text("$done of ${aired.size} watched", color = Watchd.Muted, fontSize = 13.sp)
                        if (aired.isNotEmpty()) Progress(done * 100 / aired.size)
                    }
                }
            }
            item {
                StepRow("S", numbers.getOrNull(at - 1).takeIf { at > 0 }, numbers.getOrNull(at + 1).takeIf { at >= 0 }) { openSeason(showTmdbId, it) }
            }
            item { RatingsPill(season.tmdbRating, season.imdbRating, season.seasonUserRating, Modifier.padding(horizontal = 16.dp, vertical = 6.dp)) }
            item {
                val all = aired.isNotEmpty() && done == aired.size
                val pct = if (aired.isEmpty()) 0 else done * 100 / aired.size
                ActionStack(
                    listOf(
                        ActionItem("Watched", Tone.Red, all, value = "$pct%", enabled = aired.isNotEmpty(), icon = watchedIcon(all)) {
                            val (ask, detail) = if (all) "Mark season as unwatched?" to "This will remove all watch events for every episode in this season."
                            else "Mark season as watched?" to "This will add a watch event for every episode in your library for this season."
                            confirm(ask, detail) {
                                haptics.performHapticFeedback(HapticFeedbackType.Confirm)
                                val before = aired.associate { it.tmdbId to (watched[it.tmdbId] == true) }
                                aired.forEach { watched[it.tmdbId] = !all }
                                app.act(
                                    if (all) "$title unmarked" else "$title marked watched",
                                    action = { if (all) unwatchSeason(showTmdbId, seasonNumber) else markSeasonWatched(showTmdbId, seasonNumber) },
                                    onFail = { watched.putAll(before) },
                                    undo = { if (all) markSeasonWatched(showTmdbId, seasonNumber) else unwatchSeason(showTmdbId, seasonNumber) },
                                    onUndo = { watched.putAll(before) },
                                )
                            }
                        },
                        ActionItem("Collection", Tone.Purple, season.seasonCollectionPct > 0, value = "${season.seasonCollectionPct}%", icon = CollectionIcon) {
                            // Your disc of this season, else the show's discs.
                            season.seasonDiscId?.let(openDisc) ?: scope.launch {
                                openDiscs(runCatching { app.api.show(showTmdbId).discs }.getOrDefault(emptyList()))
                            }
                        },
                    ),
                )
            }
            if (!season.overview.isNullOrBlank()) {
                item { Text(season.overview, color = Watchd.Muted, modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp)) }
            }
            items(season.episodes, key = { it.tmdbId }) { episode ->
                val target = WatchTarget(episode.tmdbId, "episode", episode.title, showTmdbId, seasonNumber, episode.episodeNumber, episode.runtime)
                EpisodeRow(episode, watched[episode.tmdbId] == true, onOpen = { openEpisode(showTmdbId, seasonNumber, episode.episodeNumber) }, onLongPress = { app.openWatchSheet(target, reload) }) {
                    haptics.performHapticFeedback(HapticFeedbackType.Confirm)
                    val was = watched[episode.tmdbId] == true
                    watched[episode.tmdbId] = !was
                    app.act(
                        if (was) "Unmarked ${episodeCode(seasonNumber, episode.episodeNumber)}" else "Marked ${episodeCode(seasonNumber, episode.episodeNumber)} watched",
                        action = { if (was) unwatch(episode.tmdbId, "episode") else markWatched(episode.tmdbId, "episode") },
                        onFail = { watched[episode.tmdbId] = was },
                        undo = { if (was) markWatched(episode.tmdbId, "episode") else unwatch(episode.tmdbId, "episode") },
                        onUndo = { watched[episode.tmdbId] = was },
                    )
                }
            }
        }
    }
}

/**
 * One episode, as the site's episode page: its still, the show and season it
 * belongs to (tap for them), the step to the episodes either side, ratings,
 * the site's buttons, the story, and its cast and guest stars.
 */
@Composable
fun EpisodeScreen(
    showTmdbId: Int, seasonNumber: Int, episodeNumber: Int, onBack: () -> Unit,
    openShow: (Int) -> Unit, openSeason: (Int, Int) -> Unit, openEpisode: (Int, Int, Int) -> Unit,
    openPerson: (Int) -> Unit, openDisc: (Int) -> Unit,
) {
    val (state, reload) = rememberLoad(Triple(showTmdbId, seasonNumber, episodeNumber), saved("episode-$showTmdbId-$seasonNumber-$episodeNumber")) {
        episode(showTmdbId, seasonNumber, episodeNumber)
    }
    val app = LocalApp.current
    val list = rememberLazyListState()
    val scope = rememberCoroutineScope()
    LoadContent(state, reload) { ep ->
        var inLists by remember(ep) { mutableStateOf(ep.inLists) }
        var listsOpen by remember { mutableStateOf(false) }
        val openDiscs = rememberDiscOpener(openDisc, ep.show?.title)
        val code = episodeCode(ep.seasonNumber, ep.episodeNumber)
        val numbers = ep.episodes.map { it.episodeNumber }
        val at = numbers.indexOf(ep.episodeNumber)
        DetailScaffold(ep.title ?: code, list, onBack) {
            item {
                DetailHeader(
                    backdrop = ep.stillPath ?: ep.show?.backdropPath, poster = ep.show?.posterPath, title = ep.title ?: code,
                    facts = listOfNotNull(code, ep.airDate?.let { formatDate(it) }, ep.runtime?.takeIf { it > 0 }?.let { "$it min" }),
                )
            }
            item {
                // The show, then the season: each opens its page.
                Row(Modifier.padding(horizontal = 16.dp, vertical = 4.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text(
                        ep.show?.title.orEmpty(), color = Watchd.Text, fontWeight = FontWeight.Bold,
                        modifier = Modifier.clip(RoundedCornerShape(8.dp)).clickable { openShow(showTmdbId) }.padding(vertical = 6.dp, horizontal = 2.dp),
                    )
                    Text("  ·  ", color = Watchd.Faint)
                    Text(
                        "Season ${ep.seasonNumber}", color = Watchd.Red, fontWeight = FontWeight.Bold,
                        modifier = Modifier.clip(RoundedCornerShape(8.dp)).clickable { openSeason(showTmdbId, ep.seasonNumber) }.padding(vertical = 6.dp, horizontal = 2.dp),
                    )
                }
            }
            item {
                StepRow("E", numbers.getOrNull(at - 1).takeIf { at > 0 }, numbers.getOrNull(at + 1).takeIf { at >= 0 }) {
                    openEpisode(showTmdbId, ep.seasonNumber, it)
                }
            }
            ep.badge?.let { item { EpisodeBadge(it, Modifier.padding(horizontal = 16.dp, vertical = 4.dp)) } }
            item { RatingsPill(ep.tmdbRating, ep.imdbRating, ep.userRating, Modifier.padding(horizontal = 16.dp, vertical = 10.dp)) }
            ep.tmdbId?.let { id ->
                item {
                    ActionStack(
                        listOf(
                            ActionItem("Watched", Tone.Red, ep.watched, value = ep.playCount.takeIf { it > 1 }?.let { "$it×" }, icon = watchedIcon(ep.watched)) {
                                app.openWatchSheet(WatchTarget(id, "episode", ep.title, showTmdbId, ep.seasonNumber, ep.episodeNumber, ep.runtime), reload)
                            },
                            ActionItem("Lists", Tone.Sky, inLists.isNotEmpty(), icon = ListsIcon) { listsOpen = true },
                            ActionItem("Collection", Tone.Purple, ep.collectionPct > 0, icon = CollectionIcon) {
                                scope.launch { openDiscs(runCatching { app.api.show(showTmdbId).discs }.getOrDefault(emptyList())) }
                            },
                        ),
                    )
                }
            }
            item { Overview(null, ep.overview, emptyList()) }
            item { CastTabs(ep.cast, ep.guestStars, openPerson) }
            item { CrewSection(ep.crew, openPerson, title = "Episode Crew") }
        }
        if (listsOpen) ep.tmdbId?.let { id -> ListsSheet(id, "episode", ep.title ?: code, inLists, onChanged = { inLists = it }) { listsOpen = false } }
    }
}

/** Your rating and the dialog that sets it, shown at once and put back if the server says no. */
private class RatingControl(val value: Double?, val open: () -> Unit)

@Composable
private fun rememberRating(tmdbId: Int, mediaType: String, mine: Double?): RatingControl {
    val app = LocalApp.current
    var rating by remember(tmdbId, mine) { mutableStateOf(mine) }
    var picking by remember { mutableStateOf(false) }
    if (picking) {
        RateDialog(rating, onDismiss = { picking = false }, onPick = { value ->
            picking = false
            val before = rating
            rating = value
            app.act(
                if (value == null) "Rating cleared" else "Rated ${outOfTen(value)}/10",
                action = { if (value == null) unrate(tmdbId, mediaType) else rate(tmdbId, mediaType, value) },
                onFail = { rating = before },
            )
        })
    }
    return RatingControl(rating) { picking = true }
}

/**
 * The Collection button: your one disc opens, several come up to pick from,
 * and with none it says so (discs are added on the computer).
 */
@Composable
private fun rememberDiscOpener(openDisc: (Int) -> Unit, seriesTitle: String? = null): (List<Disc>) -> Unit {
    val app = LocalApp.current
    var sheet by remember { mutableStateOf<List<Disc>?>(null) }
    sheet?.let { discs -> DiscsSheet(discs, seriesTitle, openDisc = { sheet = null; openDisc(it) }) { sheet = null } }
    return { discs ->
        when {
            discs.size == 1 -> openDisc(discs.first().id)
            discs.size > 1 -> sheet = discs
            else -> app.act("Not in your collection", action = {}, onFail = {})
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun DiscsSheet(discs: List<Disc>, seriesTitle: String?, openDisc: (Int) -> Unit, onDismiss: () -> Unit) {
    ModalBottomSheet(onDismissRequest = onDismiss, containerColor = Watchd.Background, contentColor = Watchd.Text) {
        Text("Your discs", style = MaterialTheme.typography.headlineSmall, modifier = Modifier.padding(start = 20.dp, bottom = 4.dp))
        OnDiscChips(discs, seriesTitle, openDisc)
        Spacer(Modifier.height(24.dp))
    }
}

/** Asks first, as the site does before marking a whole show or season. */
@Composable
private fun rememberConfirm(): (String, String, () -> Unit) -> Unit {
    var ask by remember { mutableStateOf<Triple<String, String, () -> Unit>?>(null) }
    ask?.let { (title, text, yes) ->
        AlertDialog(
            onDismissRequest = { ask = null }, containerColor = Watchd.Surface,
            title = { Text(title) }, text = { Text(text, color = Watchd.Muted) },
            confirmButton = { TextButton(onClick = { ask = null; yes() }) { Text("Confirm", color = Watchd.Red, fontWeight = FontWeight.Bold) } },
            dismissButton = { TextButton(onClick = { ask = null }) { Text("Cancel", color = Watchd.Muted) } },
        )
    }
    return { title, text, yes -> ask = Triple(title, text, yes) }
}

/** Radarr or Sonarr, as the site's last button: done once it's there or asked for. */
@Composable
private fun requestItem(mediaType: String, tmdbId: Int, enabled: Boolean, monitored: Boolean, status: String?, done: Boolean): ActionItem? {
    if (!enabled) return null
    val app = LocalApp.current
    var asked by remember(tmdbId) { mutableStateOf(false) }
    val sent = monitored || status != null || asked || done
    val service = if (mediaType == "movie") "Radarr" else "Sonarr"
    return ActionItem(service, Tone.Orange, sent, enabled = !sent, icon = RequestIcon) {
        asked = true
        app.act("Sent to $service", action = { requestMedia(mediaType, tmdbId) }, onFail = { asked = false })
    }
}

/**
 * An episode as Trakt lays them out: the still, with the W and IMDb rating
 * under it, then the code and title, date, runtime and any premiere or finale,
 * and the synopsis (tap it for all of it). The still or title opens the episode.
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun EpisodeRow(episode: Episode, watched: Boolean, onOpen: () -> Unit, onLongPress: () -> Unit, onToggle: () -> Unit) {
    var expanded by remember { mutableStateOf(false) }
    val future = isFuture(episode.airDate)
    Column(Modifier.fillMaxWidth().alpha(if (future) 0.65f else 1f).padding(horizontal = 16.dp, vertical = 12.dp)) {
        Column(Modifier.fillMaxWidth().clip(RoundedCornerShape(14.dp)).background(Watchd.Surface)) {
            AsyncImage(
                model = episode.posterPath, contentDescription = null, contentScale = ContentScale.Crop,
                modifier = Modifier.fillMaxWidth().aspectRatio(16f / 9f).background(Watchd.SurfaceHigh).clickable(onClick = onOpen),
            )
            Row(Modifier.fillMaxWidth().padding(start = 4.dp, end = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                if (!future) WatchButton(watched, onTap = onToggle, onLongPress = onLongPress) else Spacer(Modifier.height(48.dp))
                Spacer(Modifier.weight(1f))
                ImdbBadge(episode.imdbRating)
            }
        }
        Text(
            buildAnnotatedString {
                withStyle(SpanStyle(color = Watchd.Red)) { append(episodeCode(episode.seasonNumber, episode.episodeNumber)) }
                append(" ${episode.title.orEmpty()}")
            },
            fontWeight = FontWeight.Black, fontSize = 19.sp, lineHeight = 23.sp,
            modifier = Modifier.padding(top = 12.dp).clickable(onClick = onOpen),
        )
        FlowRow(Modifier.padding(top = 8.dp), horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            episode.airDate?.let {
                Text(
                    (if (future) "Airs " else "") + formatDate(it), color = Color.White, fontSize = 12.sp, fontWeight = FontWeight.ExtraBold,
                    modifier = Modifier.clip(RoundedCornerShape(6.dp)).background(Watchd.Red).padding(horizontal = 8.dp, vertical = 4.dp),
                )
            }
            episode.runtime?.takeIf { it > 0 }?.let {
                Text(
                    "${it}m", color = Watchd.Text, fontSize = 12.sp, fontWeight = FontWeight.ExtraBold,
                    modifier = Modifier.clip(RoundedCornerShape(6.dp)).background(Watchd.SurfaceHigh).padding(horizontal = 8.dp, vertical = 4.dp),
                )
            }
            EpisodeBadge(episode.badge)
        }
        if (!episode.overview.isNullOrBlank()) {
            Text(
                episode.overview, color = Watchd.Muted, maxLines = if (expanded) Int.MAX_VALUE else 3, overflow = TextOverflow.Ellipsis,
                modifier = Modifier.padding(top = 10.dp).clickable { expanded = !expanded },
            )
        }
    }
}

// ------------------------------------------------------------------ shared pieces

/**
 * A detail page: the list under a top bar that is clear over the backdrop
 * and fills in, with the title, once the page scrolls.
 */
@Composable
internal fun DetailScaffold(title: String, list: LazyListState, onBack: () -> Unit, header: Boolean = true, content: LazyListScope.() -> Unit) {
    val solid by remember {
        derivedStateOf { if (!header || list.firstVisibleItemIndex > 0) 1f else (list.firstVisibleItemScrollOffset / 500f).coerceIn(0f, 1f) }
    }
    Box(Modifier.fillMaxSize()) {
        LazyColumn(Modifier.fillMaxSize(), state = list, contentPadding = PaddingValues(bottom = 32.dp), content = content)
        Row(
            Modifier.fillMaxWidth().background(Watchd.Background.copy(alpha = solid)).statusBarsPadding().height(56.dp).padding(horizontal = 4.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            IconButton(
                onClick = onBack,
                colors = IconButtonDefaults.iconButtonColors(containerColor = Color.Black.copy(alpha = 0.5f * (1 - solid))),
            ) { Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back", tint = Color.White) }
            Text(
                title, style = MaterialTheme.typography.titleMedium, maxLines = 1, overflow = TextOverflow.Ellipsis,
                modifier = Modifier.padding(start = 8.dp).alpha(if (header) solid else 1f),
            )
        }
    }
}

@Composable
internal fun DetailHeader(backdrop: String?, poster: String?, title: String, facts: List<String>, cover: Boolean = false, year: String? = null) {
    // The poster overlaps the bottom of the backdrop, which fades into the page.
    BoxWithConstraints(Modifier.fillMaxWidth()) {
        val backdropHeight = maxWidth * 10 / 16
        AsyncImage(
            model = backdrop ?: poster, contentDescription = null, contentScale = ContentScale.Crop,
            modifier = Modifier.fillMaxWidth().height(backdropHeight).background(Watchd.Surface),
        )
        Box(
            Modifier.fillMaxWidth().height(backdropHeight)
                .background(Brush.verticalGradient(0f to Color.Black.copy(alpha = 0.45f), 0.4f to Color.Transparent, 1f to Watchd.Background)),
        )
        Row(
            Modifier.padding(start = 16.dp, end = 16.dp, top = backdropHeight - 64.dp),
            verticalAlignment = Alignment.Bottom,
            horizontalArrangement = Arrangement.spacedBy(14.dp),
        ) {
            // A disc's case scan keeps its own shape; posters are 2:3.
            if (cover) Cover(poster, Modifier.width(110.dp)) else Poster(poster, Modifier.width(104.dp))
            Column(Modifier.weight(1f).padding(bottom = 4.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                // The year sits beside the title, smaller and grey, as on the site.
                Text(
                    buildAnnotatedString {
                        append(title)
                        if (!year.isNullOrBlank()) withStyle(SpanStyle(color = Watchd.Faint, fontSize = 17.sp, fontWeight = FontWeight.Bold)) { append("  $year") }
                    },
                    style = MaterialTheme.typography.headlineSmall,
                )
                if (facts.isNotEmpty()) Text(facts.joinToString(" · "), color = Watchd.Muted, fontSize = 13.sp)
            }
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun Overview(tagline: String?, overview: String?, genres: List<String>) {
    Column(Modifier.padding(horizontal = 16.dp, vertical = 8.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        // The tagline, then the genres under it, as on the site.
        if (!tagline.isNullOrBlank()) Text(tagline, color = Watchd.Text, fontWeight = FontWeight.Bold)
        if (genres.isNotEmpty()) {
            FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                genres.forEach {
                    Text(
                        it.uppercase(), style = MaterialTheme.typography.labelSmall, color = Watchd.Muted,
                        modifier = Modifier.clip(RoundedCornerShape(6.dp)).background(Watchd.Surface).padding(horizontal = 8.dp, vertical = 4.dp),
                    )
                }
            }
        }
        if (!overview.isNullOrBlank()) Text(overview, color = Watchd.Muted)
    }
}

@Composable
internal fun Credit(label: String, value: String, modifier: Modifier = Modifier) {
    Column(modifier) {
        Text(label.uppercase(), style = MaterialTheme.typography.labelSmall, color = Watchd.Faint)
        Text(value, fontWeight = FontWeight.Bold)
    }
}

/**
 * Where to watch, in the same chip style as On disc above it. "Physical" only
 * repeats On disc, so it's left out when that shows.
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun WhereToWatchRow(services: List<WhereToWatch>, hasDiscs: Boolean) {
    val shown = services.distinctBy { it.name }.filterNot { hasDiscs && it.type == "physical" }
    if (shown.isEmpty()) return
    Column(Modifier.padding(horizontal = 16.dp, vertical = 8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Text("WHERE TO WATCH", color = Watchd.Faint, fontSize = 10.sp, fontWeight = FontWeight.Black, letterSpacing = 1.sp)
        FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            shown.forEach { service ->
                val shape = RoundedCornerShape(10.dp)
                Row(
                    Modifier.clip(shape).background(Watchd.Surface).border(1.dp, Watchd.SurfaceHigh, shape)
                        .padding(start = 6.dp, end = 10.dp, top = 5.dp, bottom = 5.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    if (service.logo != null) {
                        AsyncImage(service.logo, contentDescription = null, modifier = Modifier.size(22.dp).clip(RoundedCornerShape(4.dp)))
                    } else {
                        Text("▶", color = Watchd.Muted, fontSize = 11.sp, modifier = Modifier.width(22.dp), textAlign = TextAlign.Center)
                    }
                    Text(service.name, color = Watchd.Muted, fontSize = 12.sp, fontWeight = FontWeight.SemiBold)
                }
            }
        }
    }
}

/** "Mark Scout · 19 eps": the role, and for a show how much of it they're in. */
private fun role(person: Person) = listOfNotNull(
    person.character?.takeIf { it.isNotBlank() },
    person.episodeCount?.takeIf { it > 0 }?.let { "$it ep${if (it == 1) "" else "s"}" },
).joinToString(" · ")

/** Cast heading with a See all that opens everyone, then the top-billed few. */
@Composable
private fun CastSection(cast: List<Person>, openPerson: (Int) -> Unit) {
    var showAll by remember { mutableStateOf(false) }
    Row(Modifier.fillMaxWidth().padding(top = 8.dp), verticalAlignment = Alignment.CenterVertically) {
        SectionTitle("Cast", Modifier.weight(1f))
        if (cast.size > 5) {
            TextButton(onClick = { showAll = true }, modifier = Modifier.padding(end = 8.dp)) {
                Text("See all ${cast.size}", color = Watchd.Red, fontWeight = FontWeight.Bold)
            }
        }
    }
    LazyRow(contentPadding = PaddingValues(horizontal = 16.dp), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
        items(cast.take(12)) { person ->
            Column(Modifier.width(76.dp).clickable(enabled = person.tmdbId != null) { person.tmdbId?.let(openPerson) }) {
                AsyncImage(
                    model = person.profilePath, contentDescription = null, contentScale = ContentScale.Crop,
                    modifier = Modifier.fillMaxWidth().aspectRatio(3f / 4f).clip(RoundedCornerShape(8.dp)).background(Watchd.Surface),
                )
                Text(person.name, fontWeight = FontWeight.Bold, fontSize = 12.sp, lineHeight = 15.sp, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.padding(top = 6.dp))
                Text(person.character.orEmpty(), color = Watchd.Muted, fontSize = 11.sp, lineHeight = 14.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
            }
        }
    }
    if (showAll) CastSheet(cast, openPerson = { showAll = false; openPerson(it) }) { showAll = false }
}

/** Everyone in the cast, credited first; uncredited roles folded away at the end. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun CastSheet(cast: List<Person>, openPerson: (Int) -> Unit, onDismiss: () -> Unit) {
    val (credited, extras) = cast.partition { !(it.character ?: "").contains("uncredited", ignoreCase = true) }
    var showExtras by remember { mutableStateOf(false) }
    ModalBottomSheet(onDismissRequest = onDismiss, containerColor = Watchd.Surface, contentColor = Watchd.Text) {
        Text("Full cast (${cast.size})", style = MaterialTheme.typography.headlineSmall, modifier = Modifier.padding(start = 20.dp, bottom = 8.dp))
        LazyColumn(contentPadding = PaddingValues(bottom = 24.dp)) {
            items(credited) { person -> CastSheetRow(person, openPerson) }
            if (extras.isNotEmpty()) {
                item {
                    TextButton(onClick = { showExtras = !showExtras }, modifier = Modifier.padding(start = 8.dp, top = 8.dp)) {
                        Text(if (showExtras) "Hide uncredited" else "Show uncredited (${extras.size})", color = Watchd.Red, fontWeight = FontWeight.Bold)
                    }
                }
                if (showExtras) items(extras) { person -> CastSheetRow(person, openPerson) }
            }
        }
    }
}

@Composable
private fun CastSheetRow(person: Person, openPerson: (Int) -> Unit) {
    Row(
        Modifier.fillMaxWidth().clickable(enabled = person.tmdbId != null) { person.tmdbId?.let(openPerson) }.padding(horizontal = 20.dp, vertical = 6.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(14.dp),
    ) {
        AsyncImage(
            model = person.profilePath, contentDescription = null, contentScale = ContentScale.Crop,
            modifier = Modifier.size(44.dp).clip(CircleShape).background(Watchd.SurfaceHigh),
        )
        Column(Modifier.weight(1f)) {
            Text(person.name, fontWeight = FontWeight.Bold, maxLines = 1, overflow = TextOverflow.Ellipsis)
            role(person).takeIf { it.isNotEmpty() }?.let { Text(it, color = Watchd.Muted, fontSize = 13.sp, maxLines = 1, overflow = TextOverflow.Ellipsis) }
        }
    }
}

@Composable
private fun CollectionRow(parts: List<CollectionPart>, current: Int, openMovie: (Int) -> Unit) {
    LazyRow(contentPadding = PaddingValues(horizontal = 16.dp), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        items(parts.sortedBy { it.releaseDate ?: "9999" }, key = { it.tmdbId }) { part ->
            Column(Modifier.width(110.dp).clickable(enabled = part.tmdbId != current) { openMovie(part.tmdbId) }) {
                Box {
                    Poster(part.posterPath, Modifier.fillMaxWidth().alpha(if (part.tmdbId == current) 0.45f else 1f))
                    if (part.watched) WatchedMark(true, Modifier.align(Alignment.TopEnd).padding(6.dp).size(24.dp))
                }
                Text(part.title.orEmpty(), fontWeight = FontWeight.Bold, fontSize = 13.sp, maxLines = 2, overflow = TextOverflow.Ellipsis, modifier = Modifier.padding(top = 6.dp))
                year(part.releaseDate)?.let { Text(it, color = Watchd.Faint, fontSize = 12.sp) }
            }
        }
    }
}

@Composable
private fun WatchedTick(watched: Boolean, onClick: () -> Unit) {
    IconButton(onClick = onClick, modifier = Modifier.size(52.dp)) { WatchedMark(watched, Modifier.size(32.dp)) }
}

/** Mark watched / Watched, with the W: red once watched. */
@Composable
private fun WatchedButton(watched: Boolean, label: String, modifier: Modifier = Modifier, onClick: () -> Unit) {
    FilledTonalButton(
        onClick = onClick,
        modifier = modifier,
        colors = ButtonDefaults.filledTonalButtonColors(containerColor = Watchd.Surface, contentColor = Color.White),
    ) {
        WatchedMark(watched, Modifier.size(20.dp))
        Spacer(Modifier.width(8.dp))
        Text(label)
    }
}

@Composable
private fun ToggleButton(active: Boolean, label: String, icon: ImageVector, modifier: Modifier = Modifier, onClick: () -> Unit) {
    FilledTonalButton(
        onClick = onClick,
        modifier = modifier,
        colors = ButtonDefaults.filledTonalButtonColors(
            containerColor = if (active) Watchd.Red else Watchd.Surface,
            contentColor = Color.White,
        ),
    ) {
        Icon(icon, contentDescription = null, modifier = Modifier.size(18.dp))
        Spacer(Modifier.width(6.dp))
        Text(label)
    }
}

@Composable
private fun Progress(pct: Int) {
    LinearProgressIndicator(
        progress = { pct / 100f }, color = Watchd.Red, trackColor = Watchd.SurfaceHigh,
        gapSize = 0.dp, drawStopIndicator = {},
        modifier = Modifier.fillMaxWidth().padding(top = 6.dp).height(4.dp).clip(CircleShape),
    )
}

private fun isFuture(date: String?) =
    runCatching { LocalDate.parse(date).isAfter(LocalDate.now()) }.getOrDefault(false)

/** "2024-03-12" or "2024-03-12T20:15:00" as "12 Mar 2024". */
private fun formatDate(value: String): String = runCatching {
    if (value.length > 10) LocalDateTime.parse(value.take(19)).toLocalDate().format(longDate) else LocalDate.parse(value).format(longDate)
}.getOrDefault(value)


private val stripDay = DateTimeFormatter.ofPattern("EEE d MMM")

/**
 * The site's Next Episode and Recently Aired: the next episode to air and the
 * last two that aired, or for an ended show the last three. Tap one to open it.
 */
@Composable
private fun EpisodeStripRow(strip: EpisodeStrip, showTmdbId: Int, openEpisode: (Int, Int, Int) -> Unit, openAll: (() -> Unit)?) {
    val cards = listOfNotNull(strip.next) + strip.recent
    if (cards.isEmpty()) return
    Row(Modifier.fillMaxWidth().padding(top = 8.dp), verticalAlignment = Alignment.CenterVertically) {
        SectionTitle(if (strip.next != null) "Next & recently aired" else "Latest episodes", Modifier.weight(1f))
        openAll?.let { TextButton(onClick = it, modifier = Modifier.padding(end = 8.dp)) { Text("All episodes", color = Watchd.Red, fontWeight = FontWeight.Bold) } }
    }
    LazyRow(contentPadding = PaddingValues(horizontal = 16.dp), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        items(cards, key = { "${it.seasonNumber}x${it.episodeNumber}" }) { e ->
            val next = e == strip.next
            Column(
                Modifier.width(264.dp).clip(RoundedCornerShape(14.dp)).background(Watchd.Surface)
                    .clickable { openEpisode(showTmdbId, e.seasonNumber, e.episodeNumber) },
            ) {
                Box(Modifier.fillMaxWidth().aspectRatio(16f / 9f).background(Watchd.SurfaceHigh)) {
                    AsyncImage(e.stillPath, contentDescription = null, contentScale = ContentScale.Crop, modifier = Modifier.fillMaxSize())
                    Box(Modifier.fillMaxSize().background(Brush.verticalGradient(0.4f to Color.Transparent, 1f to Color.Black.copy(alpha = 0.85f))))
                    Column(Modifier.align(Alignment.BottomStart).padding(12.dp)) {
                        e.airDate?.let { date ->
                            val day = runCatching { LocalDate.parse(date).format(stripDay) }.getOrDefault(date)
                            Row(verticalAlignment = Alignment.CenterVertically) {
                                Text(
                                    listOfNotNull(day, e.airTime).joinToString(" · "), color = Color.White, fontSize = 12.sp, fontWeight = FontWeight.ExtraBold,
                                    modifier = Modifier.clip(RoundedCornerShape(6.dp)).background(Watchd.Red).padding(horizontal = 8.dp, vertical = 3.dp),
                                )
                                if (next) {
                                    val days = runCatching { java.time.temporal.ChronoUnit.DAYS.between(LocalDate.now(), LocalDate.parse(date)) }.getOrNull()
                                    days?.let { Text(if (it <= 0) "today" else if (it == 1L) "tomorrow" else "in $it days", color = Color.White, fontSize = 12.sp, fontWeight = FontWeight.Bold, modifier = Modifier.padding(start = 6.dp)) }
                                }
                            }
                        }
                        Text(
                            buildAnnotatedString {
                                withStyle(SpanStyle(color = Watchd.Red)) { append(episodeCode(e.seasonNumber, e.episodeNumber)) }
                                append(" ${e.title.orEmpty()}")
                            },
                            color = Color.White, fontWeight = FontWeight.Black, fontSize = 16.sp, maxLines = 1, overflow = TextOverflow.Ellipsis,
                            modifier = Modifier.padding(top = 6.dp),
                        )
                    }
                }
                Row(Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                    WatchedMark(e.watched, Modifier.size(22.dp))
                    // The W alone says whether it's watched.
                    Spacer(Modifier.weight(1f))
                    if (!next) ImdbBadge(e.imdbRating)
                }
            }
        }
    }
}


/** "$44.5M", "$1.2B", "$850K": a budget or box office in US dollars. */
private fun money(n: Long): String = when {
    n >= 1_000_000_000 -> "$" + "%.1f".format(n / 1e9) + "B"
    n >= 1_000_000 -> "$" + "%.1f".format(n / 1e6).removeSuffix(".0") + "M"
    else -> "$" + (n / 1000) + "K"
}


/** Rotten Tomatoes (critics and audience), Metacritic, Letterboxd and Ebert, as on the site. */
@Composable
private fun ExtraScores(scores: Map<String, MdbScore>) {
    @Composable
    fun score(label: String, value: String, colour: Color, badge: Color? = null) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(5.dp)) {
            Text(label, color = Watchd.Muted, fontSize = 11.sp, fontWeight = FontWeight.Bold)
            Text(
                value, color = if (badge != null) Color.White else colour, fontWeight = FontWeight.Black, fontSize = 14.sp,
                modifier = if (badge != null) Modifier.clip(RoundedCornerShape(4.dp)).background(badge).padding(horizontal = 5.dp, vertical = 1.dp) else Modifier,
            )
        }
    }
    val tomato = Color(0xFFFA320A)
    FlowRow(
        Modifier.padding(horizontal = 16.dp, vertical = 4.dp),
        horizontalArrangement = Arrangement.spacedBy(14.dp), verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        scores["tomatoes"]?.value?.let { score("RT", "${it.toInt()}%", if (it >= 60) tomato else Color(0xFF0AC855)) }
        scores["popcorn"]?.value?.let { score("Audience", "${it.toInt()}%", tomato) }
        scores["metacritic"]?.value?.let { v ->
            score("Metacritic", "${v.toInt()}", Color.White, if (v >= 61) Color(0xFF00CE7A) else if (v >= 40) Color(0xFFFFBD3F) else Color(0xFFFF6874))
        }
        scores["letterboxd"]?.value?.let { score("Letterboxd", "%.1f".format(it), Color(0xFF40BCF4)) }
        scores["rogerebert"]?.value?.let { score("Ebert", "$it★", Watchd.Text) }
    }
}

/** The canon lists a film is on, each opening that list. */
@Composable
private fun CanonBadges(badges: List<CanonBadge>, openCanon: (String) -> Unit) {
    val gold = Color(0xFFFACC15)
    FlowRow(
        Modifier.padding(horizontal = 16.dp, vertical = 6.dp),
        horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        badges.forEach { b ->
            Text(
                listOfNotNull(b.rank?.let { "#$it" }, b.name).joinToString(" "),
                color = gold, fontSize = 12.sp, fontWeight = FontWeight.Bold,
                modifier = Modifier.clip(RoundedCornerShape(50)).background(gold.copy(alpha = 0.12f))
                    .border(1.dp, gold.copy(alpha = 0.35f), RoundedCornerShape(50))
                    .clickable { openCanon(b.slug) }.padding(horizontal = 10.dp, vertical = 4.dp),
            )
        }
    }
}

// ------------------------------------------------------------------ seasons / episode ratings

/** The site's Seasons and Episode Ratings headings: the one showing in red. */
@Composable
private fun SeasonTabs(ratings: Boolean, hasRatings: Boolean, onSelect: (Boolean) -> Unit) {
    Row(Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, top = 16.dp, bottom = 8.dp), horizontalArrangement = Arrangement.spacedBy(24.dp)) {
        listOf(false to "SEASONS", true to "EPISODE RATINGS").forEach { (tab, name) ->
            if (tab && !hasRatings) return@forEach
            Text(
                name, fontSize = 26.sp, fontWeight = FontWeight.Black, letterSpacing = (-1).sp,
                color = if (ratings == tab) Color(0xFFEF4444) else Watchd.Faint,
                modifier = Modifier.clip(RoundedCornerShape(6.dp)).clickable { onSelect(tab) },
            )
        }
    }
}

/** 5 and under red, about 7 amber, 9 and over green, as on the site. */
private fun heatColour(rating: Double): Color =
    Color.hsl(((rating - 5) / 4).coerceIn(0.0, 1.0).toFloat() * 125f, 0.62f, 0.40f)

/** One row per season (with its average), one square per aired episode; a square opens its episode. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun RatingHeatmapGrid(seasons: List<HeatmapSeason>, openEpisode: (Int, Int) -> Unit) {
    Column(
        Modifier.padding(horizontal = 16.dp, vertical = 4.dp).fillMaxWidth()
            .clip(RoundedCornerShape(18.dp)).background(Watchd.Surface).padding(12.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        seasons.forEach { season ->
            val rated = season.episodes.mapNotNull { it.rating }
            Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                Column(Modifier.width(44.dp).padding(top = 4.dp)) {
                    Text("S${season.seasonNumber}", fontWeight = FontWeight.Black, fontSize = 13.sp, color = Watchd.Muted)
                    if (rated.isNotEmpty()) Text("avg %.1f".format(rated.average()), fontSize = 10.sp, color = Watchd.Faint)
                }
                FlowRow(Modifier.weight(1f), horizontalArrangement = Arrangement.spacedBy(4.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    season.episodes.forEach { ep ->
                        Box(
                            Modifier.size(width = 34.dp, height = 26.dp).clip(RoundedCornerShape(6.dp))
                                .background(ep.rating?.let { heatColour(it) } ?: Watchd.SurfaceHigh)
                                .clickable { openEpisode(season.seasonNumber, ep.episodeNumber) },
                            contentAlignment = Alignment.Center,
                        ) {
                            Text(
                                ep.rating?.let { "%.1f".format(it) } ?: "–", fontSize = 10.sp, fontWeight = FontWeight.Bold,
                                color = if (ep.rating != null) Color.White else Watchd.Faint,
                            )
                        }
                    }
                }
            }
        }
    }
}

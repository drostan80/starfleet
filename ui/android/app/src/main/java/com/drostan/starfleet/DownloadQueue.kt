package com.drostan.starfleet

/**
 * What the auto-download starts next (user 2026-12-30): a few at a time, earliest air date first,
 * the next one when one finishes or fails. A failed one goes to the back and is tried again; after
 * MAX_TRIES it rests for RETRY_REST_HOURS, so one broken file never holds the others up.
 * No Android in here, so it is tested without a phone (DownloadQueueTest).
 */
object DownloadQueue {
    const val AT_ONCE_PREF = "auto_download_at_once"
    const val AT_ONCE_DEFAULT = 2
    const val AT_ONCE_MAX = 5
    const val MAX_TRIES = 3
    const val RETRY_REST_HOURS = 6L

    /** An episode (or film) the server offers; `airAt` is an ISO date or date-time, null unknown. */
    data class Wanted(val episode: BacklogEpisode, val airAt: String?)

    /** What the phone knows of one already: its status, how often it failed, when last. */
    data class Known(val status: String, val auto: Boolean, val tries: Int, val failedAt: String?)

    data class Waiting(val wanted: Wanted, val tries: Int)
    data class Plan(val start: List<Waiting>, val waiting: List<Waiting>)

    private val DAY = Regex("""^\d{4}-\d\d-\d\d.*""")

    fun plan(wanted: List<Wanted>, known: Map<String, Known>, atOnce: Int, now: java.time.Instant): Plan {
        val line = wanted.distinctBy { it.episode.id }.mapNotNull { w ->
            val k = known[w.episode.id]
            when {
                k == null -> Waiting(w, 0)
                k.status != "failed" -> null // here, on its way, or taken off this phone
                k.tries < MAX_TRIES || rested(k.failedAt, now) -> Waiting(w, k.tries)
                else -> null
            }
        }.sortedWith(
            compareBy<Waiting> { it.tries } // failed ones after the others
                .thenBy { !dated(it.wanted.airAt) }
                .thenBy { if (dated(it.wanted.airAt)) it.wanted.airAt else "" }
                .thenBy { it.wanted.episode.showTitle }
                .thenBy { it.wanted.episode.season ?: 0 }
                .thenBy { it.wanted.episode.episode ?: 0 }
        )
        // one you started yourself runs on top of these: it takes no place
        val running = known.values.count { it.status == "pending" && it.auto }
        val free = (atOnce.coerceIn(1, AT_ONCE_MAX) - running).coerceAtLeast(0)
        return Plan(line.take(free), line.drop(free))
    }

    private fun dated(at: String?) = at != null && DAY.matches(at)

    private fun rested(failedAt: String?, now: java.time.Instant): Boolean {
        val at = try { java.time.Instant.parse(failedAt ?: return true) } catch (e: Exception) { return true }
        return !at.plusSeconds(RETRY_REST_HOURS * 3600).isAfter(now)
    }
}

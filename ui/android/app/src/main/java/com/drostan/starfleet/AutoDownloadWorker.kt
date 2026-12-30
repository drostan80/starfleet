package com.drostan.starfleet

import android.app.DownloadManager
import android.content.Context
import android.os.Build
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.OutOfQuotaPolicy
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.util.concurrent.TimeUnit

/**
 * A4 (DESIGN.md §8) — periodic backlog -> diff -> enqueue, gated to
 * NetworkType.UNMETERED unconditionally: this is the one part of the
 * download story with no user-facing toggle (unlike the manual-download
 * Wi-Fi-only checkbox) — an automatic background job has no business
 * spending someone's cellular data on its own initiative, unlimited plan
 * or not.
 *
 * Also flushes WatchEventRetryQueue (step 37) on the same cadence —
 * reusing this periodic tick rather than inventing a second schedule for
 * what's fundamentally the same "phone home when a good connection shows
 * up" concern.
 *
 * Notification: no dedicated channel/manager built for this — A2's own
 * DownloadManager.Request already sets
 * VISIBILITY_VISIBLE_NOTIFY_COMPLETED, and DownloadManager posts that
 * notification itself from the system's own notification channel,
 * regardless of who enqueued the request. Nothing extra needed here.
 */
class AutoDownloadWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {

    companion object {
        private const val WORK_NAME = "auto_download"
        private const val NOW_NAME = "auto_download_now"
        private const val NEXT_NAME = "auto_download_next"
        private const val INTERVAL_MINUTES = 30L

        /**
         * 2026-11-12: a check also runs on app launch and from the Downloads page's "Check now"
         * button, beside the 30-minute tick. One run at a time across all of them: two runs side
         * by side would both see an episode as missing and download it twice (seen live once,
         * see MainActivity), so every run takes this lock first.
         */
        private val runLock = Mutex()

        private fun isEnabled(context: Context): Boolean {
            val prefs = context.getSharedPreferences("starfleet", Context.MODE_PRIVATE)
            return prefs.getBoolean("auto_download_enabled", true) ||
                prefs.getFloat("auto_delete_watched_hours", 0f) > 0f
        }

        /**
         * One check right away (app launch, "Check now"), Wi-Fi only like the tick: without
         * Wi-Fi it waits for it. A request made while one is already queued or running is
         * dropped (KEEP). Returns false when both auto-download and auto-delete are off.
         */
        fun runNow(context: Context): Boolean {
            if (!isEnabled(context)) return false
            val request = OneTimeWorkRequestBuilder<AutoDownloadWorker>()
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.UNMETERED).build())
                .build()
            WorkManager.getInstance(context).enqueueUniqueWork(NOW_NAME, ExistingWorkPolicy.KEEP, request)
            return true
        }

        /**
         * Reconciles any "pending" row against DownloadManager's own record by
         * dm_id. DownloadManager keeps its own record whatever happens to the
         * app; DownloadDoneReceiver calls this, and every check does too. Confirmed live: a file that
         * genuinely finished (present on disk) stayed "pending" in our index
         * after the app process was killed mid-download-cycle, until this
         * reconciliation caught it back up on the next tick.
         */
        fun reconcilePending(context: Context, db: DownloadDatabase) {
            val dm = context.getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
            for (row in db.listAll().filter { it.status == "pending" && it.dmId != null }) {
                dm.query(DownloadManager.Query().setFilterById(row.dmId!!)).use { c ->
                    if (!c.moveToFirst()) { // gone from DownloadManager: cancelled in the phone's own list
                        db.markFailed(row.dmId, cancelled = true)
                        return@use
                    }
                    when (c.getInt(c.getColumnIndexOrThrow(DownloadManager.COLUMN_STATUS))) {
                        DownloadManager.STATUS_SUCCESSFUL -> {
                            val localUri = c.getString(c.getColumnIndexOrThrow(DownloadManager.COLUMN_LOCAL_URI)) ?: ""
                            val size = c.getLong(c.getColumnIndexOrThrow(DownloadManager.COLUMN_TOTAL_SIZE_BYTES))
                            db.markComplete(row.dmId, localUri, size)
                        }
                        DownloadManager.STATUS_FAILED -> db.markFailed(row.dmId)
                    }
                }
            }
        }

        /**
         * One finished or failed (2026-12-30): a check to start the next. Queued behind a running
         * one, never dropped: that one may have counted the places before this one was free.
         */
        fun next(context: Context) {
            if (!isEnabled(context)) return
            val request = OneTimeWorkRequestBuilder<AutoDownloadWorker>()
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.UNMETERED).build())
                .apply {
                    // before Android 12 this needs a notification of its own: the plain kind there
                    if (Build.VERSION.SDK_INT >= 31) setExpedited(OutOfQuotaPolicy.RUN_AS_NON_EXPEDITED_WORK_REQUEST)
                }
                .build()
            WorkManager.getInstance(context)
                .enqueueUniqueWork(NEXT_NAME, ExistingWorkPolicy.APPEND_OR_REPLACE, request)
        }

        /**
         * On/off toggle (2026-09-20, user request) — previously there was
         * no way to disable auto-download short of never setting a server
         * address. Reads `auto_download_enabled` (default true, matching
         * the previous unconditional-once-configured behavior). Called
         * from MainActivity's onCreate() and from AppSettingsPlugin
         * whenever the setting changes, so toggling it off actually
         * cancels the scheduled work rather than leaving a no-op tick
         * running every 30 minutes.
         */
        fun schedule(context: Context) {
            // 2026-11-11 (user): "delete watched episodes after N hours" must work with
            // auto-download off too, so the tick also runs when only that is set (doWork
            // then deletes and stops before downloading anything).
            if (!isEnabled(context)) {
                cancel(context)
                return
            }
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.UNMETERED)
                .build()
            val request = PeriodicWorkRequestBuilder<AutoDownloadWorker>(INTERVAL_MINUTES, TimeUnit.MINUTES)
                .setConstraints(constraints)
                .build()
            WorkManager.getInstance(context).enqueueUniquePeriodicWork(
                WORK_NAME,
                ExistingPeriodicWorkPolicy.KEEP,
                request,
            )
        }

        fun cancel(context: Context) {
            WorkManager.getInstance(context).cancelUniqueWork(WORK_NAME)
        }
    }

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) { runLock.withLock { check() } }

    private fun check(): Result {
        android.util.Log.d("AutoDownloadWorker", "check start (${tags.joinToString()})")
        WatchEventRetryQueue.flush(applicationContext)

        val db = DownloadDatabase(applicationContext)

        // Found by testing, not designed in: a "pending" row whose file
        // actually finished downloading, because the completion broadcast
        // never reached DownloadPlugin's receiver — the app process had
        // already died (OOM kill, force-stop, whatever) before it could
        // fire. DownloadManager's own record of the download survives
        // process death regardless (it's a separate system service), so
        // this reconciles our index against that authoritative source
        // before doing anything else — the same "poller as safety net"
        // pattern the server side already uses for Sonarr/Radarr
        // availability, applied here to our own local index.
        reconcilePending(applicationContext, db)

        // Time-based auto-delete (2026-09-20, user request) before the
        // size-based eviction below — independent trigger, regardless of
        // whether storage_limit_gb has actually been exceeded.
        syncWatchedFromServer(applicationContext, db)
        evictWatchedPastHours(applicationContext, db)

        // Eviction before enqueueing new downloads — if the user just
        // lowered the storage limit, a fresh batch shouldn't immediately
        // blow past it again.
        evict(applicationContext, db)

        // Running only for the auto-delete (see schedule()): nothing to download.
        val autoDownload = applicationContext.getSharedPreferences("starfleet", Context.MODE_PRIVATE)
            .getBoolean("auto_download_enabled", true)
        if (!autoDownload) {
            db.setQueue(emptyList())
            return Result.success()
        }

        // The server is away: the queue stays as it is, and WorkManager asks again in a while.
        val backlog = LcarsClient.fetchBacklog(applicationContext) ?: return Result.retry()
        val rows = db.listAll().associateBy { it.episodeId }
        val plan = DownloadQueue.plan(
            backlog + LcarsClient.fetchGrabbedMovies(applicationContext),
            rows.mapValues { (_, r) -> DownloadQueue.Known(r.status, r.auto, r.tries, r.failedAt) },
            applicationContext.getSharedPreferences("starfleet", Context.MODE_PRIVATE)
                .getInt(DownloadQueue.AT_ONCE_PREF, DownloadQueue.AT_ONCE_DEFAULT),
            java.time.Instant.now(),
        )
        for ((wanted, tries) in plan.start) {
            val ep = wanted.episode
            // what a failed try left behind would make DownloadManager rename the new file
            rows[ep.id]?.let { DownloadPlugin.cancelAndDeleteFile(applicationContext, it) }
            DownloadPlugin.enqueue(
                applicationContext, ep.filePath, ep.id, ep.showId, ep.season, ep.episode,
                ep.showTitle, label(ep), auto = true, tries = tries,
            )
        }
        db.setQueue(plan.waiting.map { (w, tries) ->
            QueueRow(w.episode.id, w.episode.showTitle, label(w.episode), w.airAt, tries)
        })
        android.util.Log.d("AutoDownloadWorker", "started ${plan.start.size}, waiting ${plan.waiting.size}")

        return Result.success()
    }

    private fun label(ep: BacklogEpisode): String {
        if (ep.season == null || ep.episode == null) return ep.title ?: ""
        return listOfNotNull("S${ep.season} E${ep.episode}", ep.title).joinToString(" — ")
    }

    /**
     * 2026-11-11 (user): a download marked watched outside the app's own player (✓ by hand,
     * another device, Jellyfin) counts too: LCARS's watch time is copied into the local index, so
     * the hours below run from then. Only a watch AFTER the file was downloaded counts (a copy
     * downloaded to re-watch something is kept). Never un-marks: the local index stays the source
     * of truth (an in-app watch may not have reached LCARS yet). Only when the auto-delete is on.
     */
    private fun syncWatchedFromServer(context: Context, db: DownloadDatabase) {
        val hours = context.getSharedPreferences("starfleet", Context.MODE_PRIVATE)
            .getFloat("auto_delete_watched_hours", 0f)
        if (hours <= 0f) return
        val rows = db.listAll().filter { it.status == "complete" && !it.watched }
        if (rows.isEmpty()) return
        // a film's row is keyed by the film itself (no season/episode)
        val films = rows.filter { it.episodeId == it.showId && it.season == null && it.episode == null }
            .map { it.episodeId }.toSet()
        val times = LcarsClient.fetchWatchTimes(context, rows.map { it.episodeId }, films) ?: return
        var marked = 0
        for (row in rows) {
            val watchedAt = times[row.episodeId] ?: continue
            val downloadedAt = LcarsClient.parseInstant(row.downloadedAt)
            if (downloadedAt != null && !watchedAt.isAfter(downloadedAt)) continue
            db.markWatched(row.episodeId, watchedAt.toString())
            marked++
        }
        android.util.Log.d("AutoDownloadWorker", "watched elsewhere: ${rows.size} checked, $marked marked")
    }

    /**
     * Time-based auto-delete (2026-09-20, user request): "delete X hours
     * after marked watched", regardless of the size-based limit below —
     * a separate trigger, not a replacement. `auto_delete_watched_hours`
     * <= 0 (including unset/default 0f) means disabled.
     */
    private fun evictWatchedPastHours(context: Context, db: DownloadDatabase) {
        val hours = context.getSharedPreferences("starfleet", Context.MODE_PRIVATE)
            .getFloat("auto_delete_watched_hours", 0f)
        if (hours <= 0f) return
        for (row in db.listWatchedOlderThan(hours.toDouble())) {
            DownloadPlugin.cancelAndDeleteFile(context, row)
            db.markEvicted(row.episodeId)
        }
    }

    /**
     * A4 step 36 — "eviction source of truth" (user, 2026-09-19): reads
     * the local SQLite `watched` flag only, never waits on server
     * confirmation. Watched-oldest-first, then unwatched-oldest, until
     * under the limit. `storage_limit_gb` <= 0 (including unset/default
     * 0f) means no limit configured — nothing to evict.
     */
    private fun evict(context: Context, db: DownloadDatabase) {
        val limitGb = context.getSharedPreferences("starfleet", Context.MODE_PRIVATE)
            .getFloat("storage_limit_gb", 0f)
        if (limitGb <= 0f) return

        val limitBytes = (limitGb * 1_000_000_000L).toLong()
        val completed = db.listAll().filter { it.status == "complete" }
        var totalBytes = completed.sumOf { it.sizeBytes ?: 0L }
        if (totalBytes <= limitBytes) return

        // watched=true sorts first (compareByDescending on a Boolean puts
        // true before false), oldest-downloaded-first within each group.
        val ordered = completed.sortedWith(
            compareByDescending<DownloadRow> { it.watched }.thenBy { it.downloadedAt }
        )

        for (row in ordered) {
            if (totalBytes <= limitBytes) break
            // Shared with DownloadPlugin's own delete methods — see its
            // cancelAndDeleteFile() for why this needs both
            // DownloadManager.remove() (job cancellation) and a manual
            // file delete (remove() alone doesn't reliably delete files
            // under setDestinationInExternalFilesDir, confirmed live).
            DownloadPlugin.cancelAndDeleteFile(context, row)
            db.markEvicted(row.episodeId)
            totalBytes -= (row.sizeBytes ?: 0L)
        }
    }
}

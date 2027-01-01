package com.drostan.starfleet

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.util.Log
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.Request
import java.io.File
import java.util.concurrent.TimeUnit

/**
 * What the offline screen needs the server for, as soon as there is any connection (2027-01-01):
 * the watches marked without one are sent, with the time they were marked, and what is downloaded
 * gets its cover and its watched mark. Asked for when a watch waits, a download ends, and the app
 * starts; the auto-download's own check is Wi-Fi only, and may be off.
 */
class OfflineSync(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {
    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        // a VPN alone (Tailscale on a plane) passes for a connection
        if (Offline.noNetwork(applicationContext)) return@withContext Result.retry()
        // a score after the watches: LCARS finishes the season first
        val allSent = WatchEventRetryQueue.flush(applicationContext) && ScoreQueue.flush(applicationContext)
        val db = DownloadDatabase(applicationContext)
        AutoDownloadWorker.syncWatchedFromServer(applicationContext, db)
        fetchDetails(db)
        OfflinePage.refresh(applicationContext)
        val covers = OfflineArt.fetchMissing(applicationContext, db)
        // Connected, but not to the server (no Tailscale…): a watch is never given up, a cover is until the next start
        if (allSent && (covers || runAttemptCount >= 5)) Result.success() else Result.retry()
    }

    private fun fetchDetails(db: DownloadDatabase) {
        val ids = db.listAll().filter { it.status == "complete" || it.status == "pending" }.map { it.episodeId }
        for (some in ids.chunked(100)) {
            for ((id, json) in LcarsClient.fetchDetails(applicationContext, some) ?: return) db.setInfo(id, json)
        }
    }

    companion object {
        fun start(context: Context) {
            val request = OneTimeWorkRequestBuilder<OfflineSync>()
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .setBackoffCriteria(BackoffPolicy.LINEAR, 15, TimeUnit.SECONDS) // after a 10-hour flight: every quarter of an hour
                .build()
            // REPLACE: one that waits for its next try goes now. Two at once do no harm: flush takes turns.
            WorkManager.getInstance(context).enqueueUniqueWork("offline_sync", ExistingWorkPolicy.REPLACE, request)
        }
    }
}

/** The covers of what is downloaded, kept on the phone: one small file per show. */
object OfflineArt {
    private const val WIDTH = 500

    private fun dir(context: Context) = File(context.filesDir, "art")
    private fun target(context: Context, showId: String) = File(dir(context), "$showId-$WIDTH.jpg")

    /** The one of app 1.2 was smaller: shown until the new one is here. */
    fun file(context: Context, showId: String): File =
        target(context, showId).let { if (it.exists()) it else File(dir(context), "$showId.jpg") }

    private fun shows(db: DownloadDatabase) =
        db.listAll().filter { it.status == "complete" || it.status == "pending" }.mapNotNull { it.showId }.toSet()

    fun missing(context: Context, db: DownloadDatabase) = shows(db).filter { !file(context, it).exists() }

    /** False: one is still to be fetched. */
    fun fetchMissing(context: Context, db: DownloadDatabase): Boolean {
        val here = shows(db)
        dir(context).listFiles()?.filter { it.name.removeSuffix(".jpg").removeSuffix("-$WIDTH") !in here }?.forEach { it.delete() }
        val missing = here.filter { !target(context, it).exists() }
        if (missing.isEmpty()) return true
        val posters = LcarsClient.fetchPosters(context, missing) ?: return false
        var all = true
        for ((show, url) in posters) {
            try {
                save(context, show, url)
            } catch (e: Exception) {
                Log.d("OfflineArt", "no cover for $show: $e")
                all = false
            }
        }
        return all
    }

    private fun save(context: Context, showId: String, url: String) {
        val small = url.replace("image.tmdb.org/t/p/original", "image.tmdb.org/t/p/w500")
        val bytes = LcarsClient.http.newCall(Request.Builder().url(small).build()).execute().use {
            if (!it.isSuccessful) throw java.io.IOException("HTTP ${it.code}")
            it.body?.bytes()
        } ?: return
        val full = BitmapFactory.decodeByteArray(bytes, 0, bytes.size) ?: return
        val art = if (full.width <= WIDTH) full
        else Bitmap.createScaledBitmap(full, WIDTH, full.height * WIDTH / full.width, true)
        val to = target(context, showId)
        to.parentFile?.mkdirs()
        val part = File(to.path + ".part")
        part.outputStream().use { art.compress(Bitmap.CompressFormat.JPEG, 85, it) }
        if (part.renameTo(to)) File(dir(context), "$showId.jpg").delete()
    }
}

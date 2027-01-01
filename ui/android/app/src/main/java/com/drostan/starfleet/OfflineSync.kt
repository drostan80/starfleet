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
        val allSent = WatchEventRetryQueue.flush(applicationContext)
        val db = DownloadDatabase(applicationContext)
        AutoDownloadWorker.syncWatchedFromServer(applicationContext, db)
        val covers = OfflineArt.fetchMissing(applicationContext, db)
        // Connected, but not to the server (no Tailscale…): a watch is never given up, a cover is until the next start
        if (allSent && (covers || runAttemptCount >= 5)) Result.success() else Result.retry()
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
    private const val WIDTH = 342

    fun file(context: Context, showId: String) = File(File(context.filesDir, "art"), "$showId.jpg")

    /** False: one is still to be fetched. */
    fun fetchMissing(context: Context, db: DownloadDatabase): Boolean {
        val here = db.listAll().filter { it.status == "complete" || it.status == "pending" }.mapNotNull { it.showId }.toSet()
        file(context, "x").parentFile?.listFiles()?.filter { it.name.removeSuffix(".jpg") !in here }?.forEach { it.delete() }
        val missing = here.filter { !file(context, it).exists() }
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
        val small = url.replace("image.tmdb.org/t/p/original", "image.tmdb.org/t/p/w342")
        val bytes = LcarsClient.http.newCall(Request.Builder().url(small).build()).execute().use {
            if (!it.isSuccessful) throw java.io.IOException("HTTP ${it.code}")
            it.body?.bytes()
        } ?: return
        val full = BitmapFactory.decodeByteArray(bytes, 0, bytes.size) ?: return
        val art = if (full.width <= WIDTH) full
        else Bitmap.createScaledBitmap(full, WIDTH, full.height * WIDTH / full.width, true)
        val to = file(context, showId)
        to.parentFile?.mkdirs()
        val part = File(to.path + ".part")
        part.outputStream().use { art.compress(Bitmap.CompressFormat.JPEG, 85, it) }
        part.renameTo(to)
    }
}

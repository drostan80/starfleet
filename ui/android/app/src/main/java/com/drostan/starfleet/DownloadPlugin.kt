package com.drostan.starfleet

import android.app.DownloadManager
import android.content.Context
import android.net.Uri
import android.os.Environment
import com.getcapacitor.JSArray
import com.getcapacitor.JSObject
import com.getcapacitor.Plugin
import com.getcapacitor.PluginCall
import com.getcapacitor.PluginMethod
import com.getcapacitor.annotation.CapacitorPlugin
import java.io.File
import java.time.Instant

/**
 * A2 (DESIGN.md §8) — manual download via the system DownloadManager, not
 * Capacitor's own Filesystem.downloadFile (dies when the WebView is
 * backgrounded — DESIGN.md's own "Android hurdles"). DownloadManager gives
 * background/resume/notifications for free; A4's AutoDownloadWorker will
 * enqueue through this same path later.
 *
 * The local index (DownloadDatabase) is keyed by GraphQL episode id, not
 * dm_id — dm_id is only the transient handle DownloadManager itself uses
 * to report completion; the web client only ever thinks in episode ids.
 */
@CapacitorPlugin(name = "Download")
class DownloadPlugin : Plugin() {

    companion object {
        fun freeBytes(context: Context): Long =
            context.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS)?.usableSpace ?: 0L

        /** Taken off this device by you, here or on the offline screen. */
        fun remove(context: Context, db: DownloadDatabase, ids: List<String>) {
            for (id in ids) {
                // The row stays, as "removed": without it the auto-download would fetch the file again
                val row = db.get(id) ?: continue
                db.markRemoved(id)
                cancelAndDeleteFile(context, row)
            }
            AutoDownloadWorker.next(context) // their place is free
        }

        /**
         * A4 — shared by this plugin's own @PluginMethod (JS-triggered) and
         * AutoDownloadWorker (background, no Plugin/PluginCall in scope):
         * the actual DownloadManager request + index write is identical
         * either way, only where the params come from differs. Returns
         * null if no server is configured (caller decides how to surface
         * that — a rejected PluginCall vs. just skipping in the worker).
         */
        fun enqueue(
            context: Context,
            filePath: String,
            episodeId: String,
            showId: String?,
            season: Int?,
            episodeNum: Int?,
            showTitle: String,
            label: String,
            auto: Boolean = false,
            tries: Int = 0,
        ): Long? {
            val prefs = context.getSharedPreferences("starfleet", Context.MODE_PRIVATE)
            val serverUrl = prefs.getString("server_url", null) ?: return null

            val mediaUrl = MediaUrl.build(serverUrl, filePath)
            val filename = filePath.substringAfterLast('/')
            // User setting (ServerSetupActivity), default false — most of
            // the user's data is unlimited; this is the flip-it-before-
            // travelling escape hatch, not the default posture. Applies to
            // auto-downloads too (A4) — same setting either path.
            val wifiOnly = prefs.getBoolean("downloads_wifi_only", false)

            val request = DownloadManager.Request(Uri.parse(mediaUrl)).apply {
                setTitle(label.ifEmpty { filename })
                setDescription(showTitle)
                setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                setDestinationInExternalFilesDir(context, Environment.DIRECTORY_DOWNLOADS, filename)
                setAllowedOverMetered(!wifiOnly)
                setAllowedOverRoaming(!wifiOnly)
            }

            val dm = context.getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
            val dmId = dm.enqueue(request)
            DownloadDatabase(context).insertPending(
                episodeId, filePath, showId, season, episodeNum, showTitle, label, dmId, Instant.now().toString(),
                auto, tries,
            )
            return dmId
        }

        /**
         * Shared by DownloadPlugin's own deleteDownload/deleteAllDownloads
         * and AutoDownloadWorker's eviction — same reasoning as enqueue()
         * above for why this lives here instead of being duplicated.
         *
         * Found by testing, not designed in, in two layers:
         * 1. A hard row-delete alone left an in-progress ("pending", no
         *    local_uri yet) download's underlying DownloadManager job
         *    completely untouched — it kept downloading regardless,
         *    eventually finishing as a file our index knew nothing about
         *    (visible as DownloadManager's own auto-renamed "-1" duplicate
         *    the next time something tried to write the same filename).
         *    dm.remove(dmId) cancels that.
         * 2. dm.remove() alone then turned out NOT to reliably delete the
         *    file for a destination set via setDestinationInExternalFilesDir
         *    (confirmed live: called it on a fully completed download,
         *    the file was still sitting there afterward) — Android's own
         *    "if there is a downloaded file... it is deleted" guarantee is
         *    reliable for the public Downloads directory DownloadManager
         *    genuinely owns, not for an app-private external dir. So this
         *    also deletes the file itself directly: row.localUri when
         *    known (a completed download), else the same filename
         *    enqueue() itself derived (a pending one that may have
         *    finished writing without us knowing it yet).
         */
        fun cancelAndDeleteFile(context: Context, row: DownloadRow?) {
            if (row == null) return
            row.dmId?.let { dmId ->
                (context.getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager).remove(dmId)
            }
            val path = row.localUri?.let { Uri.parse(it).path }
                ?: File(context.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS), row.filePath.substringAfterLast('/')).path
            try {
                File(path).delete()
            } catch (e: Exception) {
                // Best-effort — the DB row is removed either way by the caller.
            }
        }
    }

    private lateinit var db: DownloadDatabase

    /** What finished meanwhile is told by DownloadDoneReceiver (in the manifest). */
    override fun load() {
        db = DownloadDatabase(context)
    }

    @PluginMethod
    fun download(call: PluginCall) {
        val filePath = call.getString("path")
        val episodeId = call.getString("episodeId")
        val showId = call.getString("showId")
        val season = call.getInt("season")
        val episodeNum = call.getInt("episode")
        val showTitle = call.getString("showTitle", "") ?: ""
        val label = call.getString("label", "") ?: ""

        if (filePath == null || episodeId == null) {
            call.reject("path and episodeId are required")
            return
        }

        val dmId = enqueue(context, filePath, episodeId, showId, season, episodeNum, showTitle, label)
        if (dmId == null) {
            call.reject("no server configured")
            return
        }
        call.resolve(JSObject().apply { put("downloadId", dmId) })
    }

    @PluginMethod
    fun listDownloads(call: PluginCall) {
        val dm = context.getSystemService(Context.DOWNLOAD_SERVICE) as DownloadManager
        val arr = JSArray()
        for (row in db.listAll()) {
            arr.put(JSObject().apply {
                put("episodeId", row.episodeId)
                put("filePath", row.filePath)
                put("showTitle", row.showTitle ?: "")
                put("label", row.label ?: "")
                put("localUri", row.localUri)
                put("sizeBytes", row.sizeBytes ?: 0L)
                put("downloadedAt", row.downloadedAt)
                put("watched", row.watched)
                put("status", row.status)
                put("tries", row.tries)
                put("auto", row.auto)
                if (row.status == "pending") percent(dm, row.dmId)?.let { put("percent", it) }
            })
        }
        call.resolve(JSObject().apply {
            put("downloads", arr)
            put("freeBytes", freeBytes(context))
            put("missingCovers", OfflineArt.missing(context, db).size)
        })
    }

    private fun percent(dm: DownloadManager, dmId: Long?): Int? {
        if (dmId == null) return null
        dm.query(DownloadManager.Query().setFilterById(dmId)).use { c ->
            if (!c.moveToFirst()) return null
            val total = c.getLong(c.getColumnIndexOrThrow(DownloadManager.COLUMN_TOTAL_SIZE_BYTES))
            val done = c.getLong(c.getColumnIndexOrThrow(DownloadManager.COLUMN_BYTES_DOWNLOADED_SO_FAR))
            return if (total > 0) (100 * done / total).toInt() else 0
        }
    }

    /** What the auto-download will start next, in order (as of its last check). */
    @PluginMethod
    fun getQueue(call: PluginCall) {
        val arr = JSArray()
        for (q in db.listQueue()) {
            arr.put(JSObject().apply {
                put("episodeId", q.episodeId)
                put("showTitle", q.showTitle)
                put("label", q.label)
                put("airAt", q.airAt)
                put("tries", q.tries)
            })
        }
        call.resolve(JSObject().apply { put("queue", arr) })
    }

    /** "Try again" on a failed one: right away, like any download you start yourself. */
    @PluginMethod
    fun retryDownload(call: PluginCall) {
        val row = call.getString("episodeId")?.let { db.get(it) }
        if (row == null || row.status != "failed") {
            call.reject("no failed download with this episodeId")
            return
        }
        cancelAndDeleteFile(context, row)
        val dmId = enqueue(
            context, row.filePath, row.episodeId, row.showId, row.season, row.episode,
            row.showTitle ?: "", row.label ?: "",
        )
        if (dmId == null) call.reject("no server configured") else call.resolve()
    }

    /** "Check now" on the Downloads page: one auto-download / auto-delete run (Wi-Fi only). */
    @PluginMethod
    fun checkNow(call: PluginCall) {
        call.resolve(JSObject().apply { put("started", AutoDownloadWorker.runNow(context)) })
    }

    @PluginMethod
    fun getLocalUri(call: PluginCall) {
        val episodeId = call.getString("episodeId")
        if (episodeId == null) {
            call.reject("episodeId is required")
            return
        }
        val row = db.get(episodeId)
        call.resolve(JSObject().apply {
            put("localUri", if (row?.status == "complete") row.localUri else null)
        })
    }

    @PluginMethod
    fun deleteDownload(call: PluginCall) {
        val episodeId = call.getString("episodeId")
        if (episodeId == null) {
            call.reject("episodeId is required")
            return
        }
        remove(context, db, listOf(episodeId))
        call.resolve()
    }

    @PluginMethod
    fun deleteAllDownloads(call: PluginCall) {
        val rows = db.listAll()
        db.removeAll()
        for (row in rows) cancelAndDeleteFile(context, row)
        call.resolve()
    }

    @PluginMethod
    fun markWatched(call: PluginCall) {
        val episodeId = call.getString("episodeId")
        if (episodeId == null) {
            call.reject("episodeId is required")
            return
        }
        db.markWatched(episodeId)
        call.resolve()
    }
}

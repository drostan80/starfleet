package com.drostan.starfleet

import android.content.Context
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject

/**
 * A4 step 37 (DESIGN.md §8) — "eviction source of truth" decision (user,
 * 2026-09-19): VlcPlugin's onActivityResult writes `watched` to the local
 * SQLite index immediately (always succeeds — that's what eviction reads,
 * DownloadDatabase.markWatched), and separately fires addWatchEvent to
 * LCARS, which may fail (offline, server down). This queue is where that
 * failed call goes instead of being lost — flushed by OfflineSync and on AutoDownloadWorker's
 * own periodic tick, decoupled from eviction timing entirely: an unflushed
 * queue entry never blocks or reverses a local watched flag.
 *
 * Plain SharedPreferences-backed JSON array, not another SQLite table —
 * expected volume is at most a few entries between successful syncs.
 */
object WatchEventRetryQueue {
    private const val PREFS_NAME = "starfleet_watch_retry"
    private const val KEY = "pending"

    // Synchronized with flush: a watch queued while the others are being sent was overwritten by flush's write.
    @Synchronized
    fun enqueue(context: Context, showId: String, season: Int?, episode: Int?, watchedAtIso: String) {
        val prefs = prefs(context)
        val arr = JSONArray(prefs.getString(KEY, "[]"))
        arr.put(
            JSONObject().apply {
                put("showId", showId)
                put("season", season ?: JSONObject.NULL)
                put("episode", episode ?: JSONObject.NULL)
                put("watchedAt", watchedAtIso)
            }
        )
        prefs.edit().putString(KEY, arr.toString()).apply()
        OfflineSync.start(context)
    }

    private fun isOf(item: JSONObject, showId: String?, season: Int?, episode: Int?) =
        item.optString("showId") == showId &&
            (if (item.isNull("season")) null else item.getInt("season")) == season &&
            (if (item.isNull("episode")) null else item.getInt("episode")) == episode

    private fun items(context: Context): List<JSONObject> =
        JSONArray(prefs(context).getString(KEY, "[]")).let { a -> List(a.length()) { a.getJSONObject(it) } }

    // Not synchronized: the offline screen asks while a flush may be waiting for the network
    fun count(context: Context): Int = items(context).size

    fun isWaiting(context: Context, showId: String?, season: Int?, episode: Int?): Boolean =
        items(context).any { isOf(it, showId, season, episode) }

    /** Takes a mark back before it is sent. False: it is no longer here. */
    @Synchronized
    fun remove(context: Context, showId: String?, season: Int?, episode: Int?): Boolean {
        val all = items(context)
        val left = all.filterNot { isOf(it, showId, season, episode) }
        if (left.size == all.size) return false
        prefs(context).edit().putString(KEY, JSONArray(left).toString()).apply()
        return true
    }

    /** Sends every queued event again; those that fail stay queued, those LCARS refuses for good are dropped.
     * Each one sent leaves the queue at once: closed halfway, the app must not send it twice. True: none left. */
    @Synchronized
    fun flush(context: Context): Boolean {
        val prefs = prefs(context)
        val waiting = items(context)
        val left = waiting.toMutableList()
        for (item in waiting) {
            val sent = LcarsClient.addWatchEvent(
                context,
                item.getString("showId"),
                if (item.isNull("season")) null else item.getInt("season"),
                if (item.isNull("episode")) null else item.getInt("episode"),
                item.getString("watchedAt"),
            )
            if (sent == WatchSend.FAILED) continue
            if (sent == WatchSend.REFUSED) Log.w("WatchEventRetryQueue", "dropped, not in LCARS: $item")
            left.remove(item)
            prefs.edit().putString(KEY, JSONArray(left).toString()).commit()
        }
        return left.isEmpty()
    }

    private fun prefs(context: Context) =
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
}

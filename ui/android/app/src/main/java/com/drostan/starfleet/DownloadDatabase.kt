package com.drostan.starfleet

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper

/**
 * A2 step 23 (DESIGN.md §8) — local download index.
 *
 * The design doc named `@capacitor-community/sqlite` (a third-party JS+
 * native bridge giving the web client raw SQL access) for this. Used a
 * plain Android SQLiteOpenHelper instead: the actual surface this index
 * needs is small and fixed (list, check-one, mark-watched, delete-one —
 * all exposed as ordinary DownloadPlugin @PluginMethods returning JSON),
 * not ad-hoc SQL from JS, so pulling in a third-party native dependency
 * (which itself bundles SQLCipher/requery) for this one hobby app's
 * download list isn't worth the added surface. Revisit only if a real
 * need for arbitrary queries from JS shows up.
 */
class DownloadDatabase(context: Context) : SQLiteOpenHelper(context, DB_NAME, null, DB_VERSION) {

    companion object {
        private const val DB_NAME = "downloads.db"
        // v2 (A4): show_id/season/episode — needed so VlcPlugin can report
        // addWatchEvent for offline playback without JS threading them
        // through separately (episodeId alone is enough to look the rest
        // up from this row).
        // v3 (2026-09-20, user request): watched_at — powers a new
        // time-based auto-delete ("delete X hours after marked watched"),
        // independent of the existing size-based eviction in
        // AutoDownloadWorker.evict(). Dropping and recreating on upgrade is
        // fine — this is a re-downloadable local cache, not data of record.
        // v4 (2026-12-30): tries/failed_at/auto and the queue. Columns are added, the table is kept:
        // dropping it would forget the files on the phone and fetch them all again.
        // v5 (2027-01-01): info (what LCARS says of it, kept as it came: lcars offline.py), and where VLC was left.
        private const val DB_VERSION = 5
        const val TABLE = "downloads"
        const val QUEUE = "download_queue"
        private const val CREATE_QUEUE = "CREATE TABLE $QUEUE (position INTEGER PRIMARY KEY," +
            " episode_id TEXT NOT NULL, show_title TEXT, label TEXT, air_at TEXT, tries INTEGER NOT NULL)"
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE $TABLE (
                episode_id TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                show_id TEXT,
                season INTEGER,
                episode INTEGER,
                show_title TEXT,
                label TEXT,
                local_uri TEXT,
                size_bytes INTEGER,
                downloaded_at TEXT NOT NULL,
                watched INTEGER NOT NULL DEFAULT 0,
                watched_at TEXT,
                dm_id INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',
                tries INTEGER NOT NULL DEFAULT 0,
                failed_at TEXT,
                auto INTEGER NOT NULL DEFAULT 0,
                info TEXT,
                position_ms INTEGER NOT NULL DEFAULT 0,
                length_ms INTEGER NOT NULL DEFAULT 0
            )
            """.trimIndent()
        )
        db.execSQL(CREATE_QUEUE)
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        if (oldVersion < 3) {
            db.execSQL("DROP TABLE IF EXISTS $TABLE")
            onCreate(db)
            return
        }
        if (oldVersion < 4) {
            db.execSQL("ALTER TABLE $TABLE ADD COLUMN tries INTEGER NOT NULL DEFAULT 0")
            db.execSQL("ALTER TABLE $TABLE ADD COLUMN failed_at TEXT")
            db.execSQL("ALTER TABLE $TABLE ADD COLUMN auto INTEGER NOT NULL DEFAULT 0")
            db.execSQL("UPDATE $TABLE SET auto = 1 WHERE status = 'pending'")
            db.execSQL(CREATE_QUEUE)
        }
        if (oldVersion < 5) {
            db.execSQL("ALTER TABLE $TABLE ADD COLUMN info TEXT")
            db.execSQL("ALTER TABLE $TABLE ADD COLUMN position_ms INTEGER NOT NULL DEFAULT 0")
            db.execSQL("ALTER TABLE $TABLE ADD COLUMN length_ms INTEGER NOT NULL DEFAULT 0")
        }
    }

    fun insertPending(
        episodeId: String,
        filePath: String,
        showId: String?,
        season: Int?,
        episodeNum: Int?,
        showTitle: String,
        label: String,
        dmId: Long,
        downloadedAt: String,
        auto: Boolean = false,
        tries: Int = 0,
    ) {
        val values = ContentValues().apply {
            put("episode_id", episodeId)
            put("file_path", filePath)
            put("show_id", showId)
            put("season", season)
            put("episode", episodeNum)
            put("show_title", showTitle)
            put("label", label)
            put("dm_id", dmId)
            put("downloaded_at", downloadedAt)
            put("status", "pending")
            put("auto", if (auto) 1 else 0)
            put("tries", tries)
        }
        writableDatabase.insertWithOnConflict(TABLE, null, values, SQLiteDatabase.CONFLICT_REPLACE)
    }

    fun markComplete(dmId: Long, localUri: String, sizeBytes: Long) {
        val values = ContentValues().apply {
            put("local_uri", localUri)
            put("size_bytes", sizeBytes)
            put("status", "complete")
        }
        writableDatabase.update(TABLE, values, "dm_id = ? AND status = 'pending'", arrayOf(dmId.toString()))
    }

    /** Counted once, however many times it is noticed. `cancelled`: stopped in the phone's own
     * download list, so not tried again at once. */
    fun markFailed(dmId: Long, cancelled: Boolean = false) {
        writableDatabase.execSQL(
            "UPDATE $TABLE SET status = 'failed', failed_at = ?, tries = MAX(tries + 1, ?)" +
                " WHERE dm_id = ? AND status = 'pending'",
            arrayOf<Any>(java.time.Instant.now().toString(), if (cancelled) DownloadQueue.MAX_TRIES else 0, dmId),
        )
    }

    /** You took it off this phone: kept as a row so it is not downloaded again. */
    fun markRemoved(episodeId: String) {
        val values = ContentValues().apply {
            put("status", "removed")
            putNull("local_uri")
            putNull("size_bytes")
        }
        writableDatabase.update(TABLE, values, "episode_id = ?", arrayOf(episodeId))
    }

    /** "Clear all": the same for every row; those deleted long ago (past any look-back) are forgotten. */
    fun removeAll() {
        val old = java.time.Instant.now().minusSeconds((LcarsClient.GRAB_WINDOW_MAX_DAYS + 1) * 86400L).toString()
        writableDatabase.delete(TABLE, "status IN ('evicted', 'removed') AND downloaded_at < ?", arrayOf(old))
        writableDatabase.execSQL(
            "UPDATE $TABLE SET status = 'removed', local_uri = NULL, size_bytes = NULL WHERE status <> 'evicted'")
    }

    fun setQueue(rows: List<QueueRow>) {
        val db = writableDatabase
        db.beginTransaction()
        try {
            db.delete(QUEUE, null, null)
            rows.forEachIndexed { i, q ->
                db.insert(QUEUE, null, ContentValues().apply {
                    put("position", i)
                    put("episode_id", q.episodeId)
                    put("show_title", q.showTitle)
                    put("label", q.label)
                    put("air_at", q.airAt)
                    put("tries", q.tries)
                })
            }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    fun listQueue(): List<QueueRow> {
        val rows = mutableListOf<QueueRow>()
        writableDatabase.query(QUEUE, null, null, null, null, null, "position").use { c ->
            while (c.moveToNext()) rows.add(QueueRow(
                c.getString(c.getColumnIndexOrThrow("episode_id")),
                c.getStringOrNull("show_title") ?: "",
                c.getStringOrNull("label") ?: "",
                c.getStringOrNull("air_at"),
                c.getInt(c.getColumnIndexOrThrow("tries")),
            ))
        }
        return rows
    }

    /**
     * A4 step 36 — a soft delete, not `delete()`: found by testing that a
     * hard delete let AutoDownloadWorker's own diff step (existingIds =
     * every episode_id in this table) immediately re-download the exact
     * episode it just evicted, on the very same tick — it's still
     * "unwatched but available" in the LCARS backlog by definition, since
     * eviction never touches LCARS's own watch_event state. Keeping the
     * row with status='evicted' (and clearing local_uri/size_bytes, since
     * the file itself really is gone) means the existing diff logic skips
     * it without needing a separate "recently evicted" cooldown mechanism.
     */
    fun markEvicted(episodeId: String) {
        val values = ContentValues().apply {
            put("status", "evicted")
            putNull("local_uri")
            putNull("size_bytes")
        }
        writableDatabase.update(TABLE, values, "episode_id = ?", arrayOf(episodeId))
    }

    fun markWatched(episodeId: String, watchedAtIso: String = java.time.Instant.now().toString()) {
        val values = ContentValues().apply {
            put("watched", 1)
            put("watched_at", watchedAtIso)
            put("position_ms", 0)
        }
        writableDatabase.update(TABLE, values, "episode_id = ?", arrayOf(episodeId))
    }

    /** Where VLC was left, to go on from there. What was watched starts over. */
    fun setPosition(episodeId: String, positionMs: Long, lengthMs: Long) {
        val values = ContentValues().apply {
            put("position_ms", positionMs)
            put("length_ms", lengthMs)
        }
        writableDatabase.update(TABLE, values, "episode_id = ? AND watched = 0", arrayOf(episodeId))
    }

    fun setInfo(episodeId: String, json: String) {
        writableDatabase.update(TABLE, ContentValues().apply { put("info", json) }, "episode_id = ?", arrayOf(episodeId))
    }

    /** A mark taken back on the offline screen. */
    fun markUnwatched(episodeId: String) {
        val values = ContentValues().apply {
            put("watched", 0)
            putNull("watched_at")
        }
        writableDatabase.update(TABLE, values, "episode_id = ?", arrayOf(episodeId))
    }

    /**
     * Rows watched at least `hours` ago and still holding a file
     * (status='complete') — candidates for the time-based auto-delete
     * setting (2026-09-20, user request), independent of the size-based
     * limit in AutoDownloadWorker.evict().
     */
    fun listWatchedOlderThan(hours: Double): List<DownloadRow> {
        val cutoff = java.time.Instant.now().minusSeconds((hours * 3600).toLong()).toString()
        return listAll().filter {
            it.status == "complete" && it.watched && it.watchedAt != null && it.watchedAt < cutoff
        }
    }

    fun get(episodeId: String): DownloadRow? {
        writableDatabase.query(
            TABLE, null, "episode_id = ?", arrayOf(episodeId), null, null, null
        ).use { c ->
            if (!c.moveToFirst()) return null
            return DownloadRow.from(c)
        }
    }

    fun listAll(): List<DownloadRow> {
        val rows = mutableListOf<DownloadRow>()
        writableDatabase.query(
            TABLE, null, null, null, null, null, "downloaded_at DESC"
        ).use { c ->
            while (c.moveToNext()) rows.add(DownloadRow.from(c))
        }
        return rows
    }

}

data class QueueRow(
    val episodeId: String, val showTitle: String, val label: String, val airAt: String?, val tries: Int,
)

data class DownloadRow(
    val episodeId: String,
    val filePath: String,
    val showId: String?,
    val season: Int?,
    val episode: Int?,
    val showTitle: String?,
    val label: String?,
    val localUri: String?,
    val sizeBytes: Long?,
    val downloadedAt: String,
    val watched: Boolean,
    val watchedAt: String?,
    val dmId: Long?,
    val status: String,
    val tries: Int = 0,
    val failedAt: String? = null,
    val auto: Boolean = false,
    val info: String? = null,
    val positionMs: Long = 0,
    val lengthMs: Long = 0,
) {
    companion object {
        fun from(c: android.database.Cursor): DownloadRow = DownloadRow(
            episodeId = c.getString(c.getColumnIndexOrThrow("episode_id")),
            filePath = c.getString(c.getColumnIndexOrThrow("file_path")),
            showId = c.getStringOrNull("show_id"),
            season = c.getIntOrNull("season"),
            episode = c.getIntOrNull("episode"),
            showTitle = c.getStringOrNull("show_title"),
            label = c.getStringOrNull("label"),
            localUri = c.getStringOrNull("local_uri"),
            sizeBytes = c.getLongOrNull("size_bytes"),
            downloadedAt = c.getString(c.getColumnIndexOrThrow("downloaded_at")),
            watched = c.getInt(c.getColumnIndexOrThrow("watched")) != 0,
            watchedAt = c.getStringOrNull("watched_at"),
            dmId = c.getLongOrNull("dm_id"),
            status = c.getString(c.getColumnIndexOrThrow("status")),
            tries = c.getInt(c.getColumnIndexOrThrow("tries")),
            failedAt = c.getStringOrNull("failed_at"),
            auto = c.getInt(c.getColumnIndexOrThrow("auto")) != 0,
            info = c.getStringOrNull("info"),
            positionMs = c.getLong(c.getColumnIndexOrThrow("position_ms")),
            lengthMs = c.getLong(c.getColumnIndexOrThrow("length_ms")),
        )
    }
}

private fun android.database.Cursor.getStringOrNull(col: String): String? {
    val i = getColumnIndexOrThrow(col)
    return if (isNull(i)) null else getString(i)
}

private fun android.database.Cursor.getLongOrNull(col: String): Long? {
    val i = getColumnIndexOrThrow(col)
    return if (isNull(i)) null else getLong(i)
}

private fun android.database.Cursor.getIntOrNull(col: String): Int? {
    val i = getColumnIndexOrThrow(col)
    return if (isNull(i)) null else getInt(i)
}

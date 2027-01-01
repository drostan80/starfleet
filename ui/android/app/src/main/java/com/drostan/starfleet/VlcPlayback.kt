package com.drostan.starfleet

import android.content.Context
import android.content.Intent
import android.media.MediaMetadataRetriever
import android.net.Uri
import android.os.SystemClock
import android.util.Log

/** Starting VLC and reading its answer: for the pages (VlcPlugin) and the offline screen. */
object VlcPlayback {
    /** Null: VLC is not installed. `local`: a file of this app, which VLC may read for this once. */
    fun intent(context: Context, media: Uri, title: String?, fromStart: Boolean, local: Boolean, position: Long = 0): Intent? {
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(media, "video/*")
            setPackage("org.videolan.vlc")
            putExtra("title", title)
            if (fromStart) putExtra("from_start", true)
            else if (position > 0) putExtra("position", position)
            if (local) addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        return if (intent.resolveActivity(context.packageManager) == null) null else intent
    }

    /**
     * The real length, read before VLC starts: VLC's own extra_duration is 0 when a file played to
     * its very end. 0: could not be read, which must never stop the playback.
     * MediaMetadataRetriever only implements AutoCloseable since API 29 (minSdk is 24): release().
     */
    fun durationMs(context: Context, media: Uri, local: Boolean): Long {
        val retriever = MediaMetadataRetriever()
        return try {
            if (local) retriever.setDataSource(context, media)
            else retriever.setDataSource(media.toString(), emptyMap())
            retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION)?.toLongOrNull() ?: 0L
        } catch (e: Exception) {
            Log.w("VlcPlayback", "length not readable, VLC's own is used", e)
            0L
        } finally {
            retriever.release()
        }
    }

    /**
     * What VLC answered. `length`: read before it started; `open`: how long VLC was open. Stopped
     * halfway, VLC (3.7.2) tells where; played to the very end it answers 0 of 0, and an older one
     * the last position with a length of 0. 0 of 0 is also a file that never started, so it only
     * counts after a while: a file on the phone starts at once, a stream may load for long.
     */
    data class Seen(val position: Long, val vlcLength: Long, val length: Long, val open: Long, val local: Boolean) {
        val duration get() = if (length > 0) length else vlcLength

        /** 90%, as the mpv helper on the desktop. */
        val watched get() = (duration > 0 && position.toDouble() / duration.toDouble() >= 0.9) ||
            (position == 0L && vlcLength == 0L && length > 0 && open >= if (local) minOf(10_000, length / 2) else length / 2)
    }

    /** Where it was left, kept for next time: not for a start by mistake, nor when VLC says nothing. */
    fun keep(db: DownloadDatabase, id: String, seen: Seen) {
        if (!seen.watched && seen.position >= 10_000 && seen.duration > seen.position) db.setPosition(id, seen.position, seen.duration)
    }

    /** `startedAt`: SystemClock.elapsedRealtime() when VLC was started. */
    fun seen(answer: Intent?, length: Long, startedAt: Long, local: Boolean) = Seen(
        answer?.getLongExtra("extra_position", -1L) ?: -1L,
        answer?.getLongExtra("extra_duration", -1L) ?: -1L,
        length, SystemClock.elapsedRealtime() - startedAt, local,
    )
}

package com.drostan.starfleet

import android.annotation.SuppressLint
import android.net.Uri
import android.os.Bundle
import android.os.SystemClock
import android.util.Log
import android.webkit.JavascriptInterface
import android.webkit.WebView
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.time.Instant
import kotlin.concurrent.thread

/**
 * What is on this phone, without the server (user 2027-01-01: long flights): films and episodes with
 * their cover, to play and to mark watched. A mark keeps the time it was made; it goes to LCARS, and
 * from there to AniList and MAL, once there is a connection (WatchEventRetryQueue, OfflineSync).
 *
 * MainActivity opens it when the server does not answer; also a shortcut of the app's icon. Its page
 * is Starfleet's own (OfflinePage) and is the only thing this WebView ever shows.
 */
class OfflineActivity : AppCompatActivity() {
    private lateinit var web: WebView
    private lateinit var db: DownloadDatabase
    private var playing: String? = null
    private var durationMs = 0L
    private var startedAt = 0L
    private var ended: String? = null // played to its end: the page offers the next one, or asks for a score
    private var ready = false

    private val vlc = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        val id = playing
        playing = null
        val seen = VlcPlayback.seen(result.data, durationMs, startedAt, true)
        Log.d("OfflineActivity", "vlc $seen watched=${seen.watched} of $id")
        if (id != null) {
            VlcPlayback.keep(db, id, seen)
            if (seen.watched) {
                ended = id
                mark(id)
            }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        db = DownloadDatabase(this)
        playing = savedInstanceState?.getString("playing") // Android may close the app behind VLC
        durationMs = savedInstanceState?.getLong("durationMs") ?: 0L
        startedAt = savedInstanceState?.getLong("startedAt") ?: 0L
        ended = savedInstanceState?.getString("ended")
        web = WebView(this).apply {
            setBackgroundColor(0xFF1A1914.toInt())
            settings.javaScriptEnabled = true
            settings.allowFileAccess = true // the covers
            addJavascriptInterface(Page(), "Offline")
        }
        val page = OfflinePage.url(this)
        web.loadUrl(page)
        if (page != OfflinePage.BUILT_IN) web.postDelayed({
            if (ready || isFinishing || isDestroyed) return@postDelayed
            Log.w("OfflineActivity", "the page from the server did not start: the app's own")
            OfflinePage.drop(this)
            web.loadUrl(OfflinePage.BUILT_IN)
        }, 6000)
        setContentView(web)
        ViewCompat.setOnApplyWindowInsetsListener(web) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout())
            v.setPadding(0, 0, 0, 0)
            (v.layoutParams as? android.view.ViewGroup.MarginLayoutParams)?.let {
                it.setMargins(bars.left, bars.top, bars.right, bars.bottom)
                v.layoutParams = it
            }
            insets
        }
        // Behind this screen is a page that did not load: back leaves the app
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() = // first what is open on the page
                web.evaluateJavascript("!!(window.back && back())") { if (it != "true") finishAffinity() }
        })
    }

    override fun onSaveInstanceState(out: Bundle) {
        super.onSaveInstanceState(out)
        out.putString("playing", playing)
        out.putLong("durationMs", durationMs)
        out.putLong("startedAt", startedAt)
        out.putString("ended", ended)
    }

    override fun onResume() {
        super.onResume()
        draw()
    }

    private fun draw() = web.evaluateJavascript("window.draw && draw()", null)

    private fun mark(id: String) {
        val row = db.get(id) ?: return
        if (row.watched && WatchEventRetryQueue.isWaiting(this, row.showId, row.season, row.episode)) return // once is enough
        val at = Instant.now().toString()
        db.markWatched(id, at)
        row.showId?.let { WatchEventRetryQueue.enqueue(this, it, row.season, row.episode, at) }
        draw()
    }

    /** Called by the page, on a thread of the WebView. */
    private inner class Page {
        @JavascriptInterface
        fun list(): String {
            AutoDownloadWorker.reconcilePending(this@OfflineActivity, db)
            val rows = JSONArray()
            for (r in db.listAll()) {
                if (r.status != "complete" || fileOf(r)?.exists() != true) continue
                val art = r.showId?.let { OfflineArt.file(this@OfflineActivity, it) }
                rows.put(JSONObject().apply {
                    put("id", r.episodeId)
                    put("showId", r.showId ?: JSONObject.NULL)
                    put("position", r.positionMs)
                    put("length", r.lengthMs)
                    put("info", r.info?.let { JSONObject(it) } ?: JSONObject.NULL)
                    put("title", r.showTitle ?: "")
                    put("label", r.label ?: "")
                    put("season", r.season ?: JSONObject.NULL)
                    put("episode", r.episode ?: JSONObject.NULL)
                    put("size", r.sizeBytes ?: 0L)
                    put("watched", r.watched)
                    put("watchedAt", r.watchedAt ?: JSONObject.NULL)
                    put("waiting", WatchEventRetryQueue.isWaiting(this@OfflineActivity, r.showId, r.season, r.episode))
                    put("art", if (art?.exists() == true) Uri.fromFile(art).toString() else JSONObject.NULL)
                })
            }
            return JSONObject().put("rows", rows)
                .put("device", if (resources.configuration.smallestScreenWidthDp >= 600) "tablet" else "phone")
                .put("network", !Offline.noNetwork(this@OfflineActivity))
                .put("freeBytes", DownloadPlugin.freeBytes(this@OfflineActivity))
                .put("scores", ScoreQueue.waiting(this@OfflineActivity))
                .put("ended", ended ?: JSONObject.NULL)
                .put("waiting", WatchEventRetryQueue.count(this@OfflineActivity)).toString()
        }

        @JavascriptInterface
        fun play(id: String) {
            val row = db.get(id) ?: return
            val file = fileOf(row) ?: return
            val uri = FileProvider.getUriForFile(this@OfflineActivity, "$packageName.fileprovider", file)
            val title = listOf(row.showTitle, row.label).filter { !it.isNullOrEmpty() }.joinToString(" — ")
            val length = VlcPlayback.durationMs(this@OfflineActivity, uri, true)
            runOnUiThread {
                val intent = VlcPlayback.intent(this@OfflineActivity, uri, title, row.watched, true, row.positionMs)
                if (intent == null) {
                    say("VLC is not installed on this phone.")
                } else if (playing == null) { // a double tap starts it once
                    playing = id
                    durationMs = length
                    startedAt = SystemClock.elapsedRealtime()
                    vlc.launch(intent)
                }
            }
        }

        @JavascriptInterface
        fun watched(id: String) = runOnUiThread { mark(id) }

        /** Only while it has not been sent: afterwards it is taken back on the show's page. */
        @JavascriptInterface
        fun undo(id: String) = runOnUiThread {
            val row = db.get(id)
            if (row != null && WatchEventRetryQueue.remove(this@OfflineActivity, row.showId, row.season, row.episode)) {
                db.markUnwatched(id)
            } else {
                say("Already sent: take it back on the show's page.")
            }
            draw()
        }

        @JavascriptInterface
        fun ready() { ready = true }

        @JavascriptInterface
        fun endedSeen() { ended = null }

        @JavascriptInterface
        fun score(json: String) = runOnUiThread { ScoreQueue.put(this@OfflineActivity, JSONObject(json)); draw() }

        @JavascriptInterface
        fun unscore(target: String) = ScoreQueue.remove(this@OfflineActivity, target)

        /** The files only: a mark or a score that waits is still sent. */
        @JavascriptInterface
        fun remove(ids: String) {
            val all = JSONArray(ids)
            DownloadPlugin.remove(this@OfflineActivity, db, List(all.length()) { all.getString(it) })
            runOnUiThread { draw() }
        }

        @JavascriptInterface
        fun connect() {
            thread {
                val there = Offline.serverAnswers(this@OfflineActivity)
                runOnUiThread {
                    if (isFinishing || isDestroyed) return@runOnUiThread
                    if (!there) {
                        say("The server does not answer yet.")
                    } else {
                        OfflineSync.start(this@OfflineActivity)
                        startActivity(android.content.Intent(this@OfflineActivity, MainActivity::class.java)
                            .putExtra(MainActivity.RELOAD, true))
                        finish()
                    }
                }
            }
        }
    }

    private fun fileOf(row: DownloadRow): File? = row.localUri?.let { Uri.parse(it).path }?.let { File(it) }

    private fun say(text: String) = web.evaluateJavascript("say(${JSONObject.quote(text)})", null)
}

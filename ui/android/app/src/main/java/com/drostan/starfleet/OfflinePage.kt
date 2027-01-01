package com.drostan.starfleet

import android.content.Context
import android.net.Uri
import android.util.Log
import okhttp3.Request
import java.io.File

/**
 * The offline screen's page (ui/src/offline.html): a copy is in the app, and the latest one is taken
 * from the server whenever there is a connection, so a change to the page needs no new app
 * (user 2027-01-01). A page that calls something this app does not have says so (`needs`) and is not used.
 */
object OfflinePage {
    /** What the page may call (OfflineActivity.Page). Raise it with each addition. */
    const val BRIDGE = 1
    const val BUILT_IN = "file:///android_asset/offline.html"

    data class Version(val content: Int, val needs: Int)

    private val MARK = Regex("""<meta name="starfleet-offline-page" content="(\d+)" data-needs="(\d+)">""")

    /** Null: not our page (a login page, half a file). */
    fun version(html: String): Version? {
        if (!html.trimEnd().endsWith("</html>")) return null
        return MARK.find(html)?.let { Version(it.groupValues[1].toInt(), it.groupValues[2].toInt()) }
    }

    /** As new as the one in the app, and made for it. */
    fun usable(saved: Version?, builtIn: Version?) =
        saved != null && saved.needs <= BRIDGE && saved.content >= (builtIn?.content ?: 0)

    private fun file(context: Context) = File(context.filesDir, "offline.html")

    private fun builtIn(context: Context) =
        version(context.assets.open("offline.html").bufferedReader().use { it.readText() })

    fun url(context: Context): String {
        val saved = file(context)
        return if (saved.exists() && usable(version(saved.readText()), builtIn(context))) Uri.fromFile(saved).toString() else BUILT_IN
    }

    /** The saved one did not work: back to the app's own. */
    fun drop(context: Context) = file(context).delete()

    fun refresh(context: Context) {
        try {
            val url = LcarsClient.serverUrl(context) ?: return
            val html = LcarsClient.http.newBuilder().followRedirects(false).build()
                .newCall(Request.Builder().url("$url/ui/offline.html").build()).execute()
                .use { if (it.code == 200) it.body?.string() else null } ?: return
            val to = file(context)
            if (!usable(version(html), builtIn(context)) || (to.exists() && to.readText() == html)) return
            val part = File(to.path + ".part")
            part.writeText(html)
            part.renameTo(to)
        } catch (e: Exception) {
            Log.d("OfflinePage", "not refreshed: $e")
        }
    }
}

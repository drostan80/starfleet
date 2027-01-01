package com.drostan.starfleet

import android.content.Context
import android.util.Log
import org.json.JSONObject

/** Scores given on the offline screen, one per season or film, until OfflineSync can send them. */
object ScoreQueue {
    private fun prefs(context: Context) = context.getSharedPreferences("starfleet_score_retry", Context.MODE_PRIVATE)

    /** {target, show, asShow, score}, as the page gives it. A new one for the same title replaces the old. */
    fun put(context: Context, score: JSONObject) {
        prefs(context).edit().putString(score.getString("target"), score.toString()).apply()
        OfflineSync.start(context)
    }

    fun remove(context: Context, target: String) = prefs(context).edit().remove(target).apply()

    private fun all(context: Context) = prefs(context).all.mapValues { JSONObject(it.value as String) }

    /** {target: score} of those still to be sent. */
    fun waiting(context: Context) = JSONObject(all(context).mapValues { it.value.getDouble("score") })

    /** True: none left. */
    @Synchronized
    fun flush(context: Context): Boolean {
        for ((target, score) in all(context)) {
            val sent = LcarsClient.sendScore(context, score)
            if (sent == WatchSend.FAILED) continue
            if (sent == WatchSend.REFUSED) Log.w("ScoreQueue", "dropped, not in LCARS: $score")
            // changed while it was being sent: the new one goes next time
            if (prefs(context).getString(target, null) == score.toString()) prefs(context).edit().remove(target).commit()
        }
        return all(context).isEmpty()
    }
}

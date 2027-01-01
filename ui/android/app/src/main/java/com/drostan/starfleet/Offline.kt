package com.drostan.starfleet

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import okhttp3.Request
import java.util.concurrent.TimeUnit

/** Can the server be reached? */
object Offline {
    /** No Wi-Fi, mobile data or cable at all. A VPN (Tailscale) stays "up" on a plane: not counted. */
    fun noNetwork(context: Context): Boolean {
        val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        @Suppress("DEPRECATION")
        return cm.allNetworks.none { n ->
            val caps = cm.getNetworkCapabilities(n) ?: return@none false
            !caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN) &&
                caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
        }
    }

    /** Any answer counts, a login page too. Blocks: not on the main thread. */
    fun serverAnswers(context: Context, seconds: Long = 8): Boolean {
        if (noNetwork(context)) return false
        val url = LcarsClient.serverUrl(context) ?: return false
        return try {
            LcarsClient.http.newBuilder().callTimeout(seconds, TimeUnit.SECONDS).build()
                .newCall(Request.Builder().url("$url/ui/favicon.ico").build()).execute().use { it.code < 500 }
        } catch (e: Exception) {
            false
        }
    }
}

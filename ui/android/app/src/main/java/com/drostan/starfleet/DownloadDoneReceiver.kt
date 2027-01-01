package com.drostan.starfleet

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.app.DownloadManager

/**
 * A download finished, failed or was cancelled (2026-12-30). In the manifest, not registered by the
 * running app, so the next one starts with the app closed too: DownloadManager sends this to the app
 * that asked for the download, which wakes it. It is only a signal: the state is read back from
 * DownloadManager by the check, so a made-up one can do no harm.
 */
class DownloadDoneReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != DownloadManager.ACTION_DOWNLOAD_COMPLETE) return
        AutoDownloadWorker.reconcilePending(context, DownloadDatabase(context))
        AutoDownloadWorker.next(context)
        OfflineSync.start(context) // its cover
    }
}

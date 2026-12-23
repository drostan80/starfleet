package com.drostan.starfleet

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Test

class WatchSendTest {
    private fun of(json: String) = WatchSend.of(JSONObject(json))

    @Test
    fun savedWhenLcarsAnswersWithTheWatch() =
        assertEquals(WatchSend.SAVED, of("""{"data": {"addWatchEvent": {"id": "w-abc123"}}}"""))

    @Test
    fun refusedOnlyWithLcarssOwnCode() =
        assertEquals(
            WatchSend.REFUSED,
            of("""{"data": null, "errors": [{"message": "x", "extensions": {"code": "WATCH_NOT_IN_LCARS"}}]}"""),
        )

    @Test
    fun everythingElseIsSentAgain() {
        assertEquals(WatchSend.FAILED, WatchSend.of(null))
        assertEquals(WatchSend.FAILED, of("{}"))
        assertEquals(WatchSend.FAILED, of("""{"data": {"addWatchEvent": null}}"""))
        assertEquals(WatchSend.FAILED, of("""{"errors": [{"message": "database is locked"}]}"""))
        assertEquals(WatchSend.FAILED, of("""{"errors": [{"message": "x", "extensions": {"code": "OTHER"}}]}"""))
    }
}

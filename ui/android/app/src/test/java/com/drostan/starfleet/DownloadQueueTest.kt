package com.drostan.starfleet

import com.drostan.starfleet.DownloadQueue.Known
import com.drostan.starfleet.DownloadQueue.Wanted
import java.time.Instant
import org.junit.Assert.assertEquals
import org.junit.Test

class DownloadQueueTest {
    private val now = Instant.parse("2026-12-30T12:00:00Z")

    private fun ep(id: String, airAt: String?) =
        Wanted(BacklogEpisode(id, "s", "Show", 1, 1, null, "/data/$id.mkv"), airAt)

    private val four = listOf(
        ep("late", "2026-12-30T10:00:00Z"), ep("none", null),
        ep("film", "2026-12-29"), ep("early", "2026-12-28T10:00:00Z"),
    )

    /** ids started | ids waiting */
    private fun plan(known: Map<String, Known> = emptyMap(), atOnce: Int = 2) =
        DownloadQueue.plan(four, known, atOnce, now).let { p ->
            p.start.joinToString(",") { it.wanted.episode.id } + "|" +
                p.waiting.joinToString(",") { it.wanted.episode.id }
        }

    private fun running(auto: Boolean = true) = Known("pending", auto, 0, null)
    private fun failed(tries: Int, at: String) = Known("failed", true, tries, at)

    @Test
    fun twoAtATimeEarliestAirDateFirst() = assertEquals("early,film|late,none", plan())

    @Test
    fun theNextStartsOnlyWhenAPlaceIsFree() {
        assertEquals("|late,none", plan(mapOf("early" to running(), "film" to running())))
        assertEquals("late|none", plan(mapOf("early" to Known("complete", true, 0, null), "film" to running())))
    }

    @Test
    fun oneYouStartedYourselfTakesNoPlace() =
        assertEquals("early,film|late,none", plan(mapOf("mine" to running(auto = false))))

    @Test
    fun aFailedOneGoesToTheBack() =
        assertEquals("film,late|none,early", plan(mapOf("early" to failed(1, "2026-12-30T11:59:00Z"))))

    @Test
    fun afterThreeTriesItRestsThenIsTriedAgain() {
        assertEquals("film,late|none", plan(mapOf("early" to failed(3, "2026-12-30T11:00:00Z"))))
        assertEquals("film,late|none,early", plan(mapOf("early" to failed(3, "2026-12-30T05:00:00Z"))))
    }

    @Test
    fun whatWasTakenOffThePhoneStaysOff() = assertEquals(
        "late,none|",
        plan(mapOf("early" to Known("evicted", true, 0, null), "film" to Known("removed", true, 0, null))),
    )

    @Test
    fun moreRunningThanAllowedStartsNothing() =
        assertEquals("|none", plan(listOf("early", "film", "late").associateWith { running() }, atOnce = 1))
}

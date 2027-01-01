package com.drostan.starfleet

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class VlcSeenTest {
    private val hour = 3_600_000L

    private fun watched(position: Long, vlc: Long, open: Long, local: Boolean = true, length: Long = hour) =
        VlcPlayback.Seen(position, vlc, length, open, local).watched

    @Test fun ninetyPercentCounts() {
        assertTrue(watched(hour * 91 / 100, hour, hour))
        assertFalse(watched(hour * 89 / 100, hour, hour))
    }

    @Test fun theLastPositionWithNoLengthCounts() = assertTrue(watched(hour * 96 / 100, 0, hour))

    @Test fun playedToTheVeryEndCounts() {
        assertTrue(watched(0, 0, hour))
        assertTrue(watched(0, 0, 60_000)) // resumed near its end
        assertTrue(watched(0, 0, hour, local = false))
    }

    @Test fun aFileThatNeverStartedDoesNot() {
        assertFalse(watched(0, 0, 3_000))
        assertFalse(watched(0, 0, 120_000, local = false)) // a stream that kept loading
        assertFalse(watched(0, hour, hour)) // open, never past the start
        assertFalse(watched(-1, -1, hour)) // no answer at all
        assertFalse(watched(0, 0, hour, length = 0))
    }
}

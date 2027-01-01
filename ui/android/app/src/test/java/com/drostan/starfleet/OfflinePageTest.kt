package com.drostan.starfleet

import com.drostan.starfleet.OfflinePage.Version
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class OfflinePageTest {
    private fun page(content: Int, needs: Int) =
        """<html><meta name="starfleet-offline-page" content="$content" data-needs="$needs"><p>Hi</p></html>""" + "\n"

    @Test fun theRealPageIsKnownAndRunsInThisApp() {
        val real = OfflinePage.version(File("../../src/offline.html").readText())
        assertTrue(OfflinePage.usable(real, real))
    }

    @Test fun aLoginPageOrHalfAPageIsNot() {
        assertNull(OfflinePage.version("<html><form>Sign in</form></html>"))
        assertNull(OfflinePage.version(page(3, 1).substringBefore("</html>")))
        assertFalse(OfflinePage.usable(null, Version(1, 1)))
    }

    @Test fun onlyAsNewAsTheAppAndMadeForIt() {
        assertEquals(Version(3, 1), OfflinePage.version(page(3, 1)))
        assertTrue(OfflinePage.usable(Version(2, 1), Version(2, 1)))
        assertFalse(OfflinePage.usable(Version(1, 1), Version(2, 1)))
        assertFalse(OfflinePage.usable(Version(9, OfflinePage.BRIDGE + 1), Version(2, 1)))
    }
}

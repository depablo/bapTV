package com.bonsaponsi.baptv

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class ReportFormUrlTest {
    private val base = "https://reports.bonsaponsi.com/v1/report"

    @Test
    fun resolvesThePathAgainstTheReportServer() {
        assertEquals("https://reports.bonsaponsi.com/r/abc?k=key",
            ReportSender.formUrl("/r/abc?k=key", base))
    }

    @Test
    fun ignoresMissingOrForeignLinks() {
        assertNull(ReportSender.formUrl(null, base))
        assertNull(ReportSender.formUrl("", base))
        assertNull(ReportSender.formUrl("https://evil.example/r/x", base))
        assertNull(ReportSender.formUrl("//evil.example/r/x", base))
        assertNull(ReportSender.formUrl("/r/x", "http://reports.example/v1/report"))
    }
}

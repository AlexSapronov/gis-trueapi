package ru.gistrueapi.warehouse

import org.junit.Assert.*
import org.junit.Test

class ScannerContractTest {
    @Test fun officeLanHttpRequiresExactConfiguredPrivateOrigin() {
        val origin="http://10.0.2.2:8001"
        assertEquals(origin,ServerPolicy.origin(origin,false,origin))
        for(url in listOf("http://10.0.2.2:8002","http://192.168.1.1:8001","http://example.com:8001")) {
            assertThrows(Exception::class.java) { ServerPolicy.origin(url,false,origin) }
        }
        assertThrows(Exception::class.java) { ServerPolicy.origin(origin,false,"") }
        assertThrows(Exception::class.java) { ServerPolicy.origin("http://example.com:8001",false,"http://example.com:8001") }
    }
    @Test fun suffixIsExplicitAndPreservesPayload() {
        val raw = "01AbCd\u001d91EE12\u001d92\"\\+/=" + "x".repeat(2000)
        assertEquals(raw, TransportSuffix.remove(raw, ""))
        assertEquals(raw, TransportSuffix.remove(raw + "\r\n", "\r\n"))
        assertEquals(" " + raw + " ", TransportSuffix.remove(" " + raw + " ", "\r"))
    }
    @Test fun oneAdapterSubscriptionAndIntentionalRepeat() {
        val a = EmulatorScannerAdapter(); val values = mutableListOf<String>()
        a.start { values.add(it) }; a.start { values.add(it) }
        a.inject("same"); a.inject("same")
        assertEquals(listOf("same", "same"), values)
        a.stop(); a.inject("ignored"); assertEquals(2, values.size)
    }
    @Test fun testHttpLimitedToLocalAddresses() {
        assertEquals("http://10.0.2.2:8001", ServerPolicy.origin("http://10.0.2.2:8001", true))
        for (url in listOf("http://example.com", "http://192.168.1.1.evil.test", "https://user:pass@example.com", "https://example.com/api")) {
            assertThrows(Exception::class.java) { ServerPolicy.origin(url, true) }
        }
        assertThrows(Exception::class.java) { ServerPolicy.origin("http://192.168.1.1", false) }
        assertFalse(ServerPolicy.sameOrigin("https://example.com.evil.test", "https://example.com"))
        assertFalse(ServerPolicy.sameOrigin("https://example.com:444", "https://example.com"))
    }
}

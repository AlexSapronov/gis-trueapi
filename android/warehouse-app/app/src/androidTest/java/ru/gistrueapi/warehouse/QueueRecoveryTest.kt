package ru.gistrueapi.warehouse

import androidx.room.Room
import androidx.test.platform.app.InstrumentationRegistry
import androidx.test.ext.junit.runners.AndroidJUnit4
import org.junit.Test
import org.junit.Assert.*
import org.junit.runner.RunWith
import org.json.JSONObject
import java.util.UUID

@RunWith(AndroidJUnit4::class)
class QueueRecoveryTest {
    @Test fun oldBackendWithoutDiscoveryIsRejectedBeforeOpeningWebView() {
        val caps=JSONObject().put("protocol",1).put("min_apk",1).put("queue_owner","native")
            .put("environment","test").put("mode","mock").put("discovery_protocol",1)
        assertTrue(ServerPolicy.compatible(caps,true))
        caps.remove("discovery_protocol")
        assertFalse(ServerPolicy.compatible(caps,true))
        caps.put("discovery_protocol",1).put("mode","live")
        assertFalse(ServerPolicy.compatible(caps,true))
    }
    @Test fun persistedScanAndSendingRecovery() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val name = "queue-test-${UUID.randomUUID()}.db"
        val raw = "01AbCd\u001d91EE12\u001d92\"\\+/=" + "x".repeat(2048)
        var db = Room.databaseBuilder(context, QueueDatabase::class.java, name).build()
        val row = QueuedScan(id=UUID.randomUUID().toString(),device="device",origin="http://10.0.2.2:8001",instance="instance",document="doc",operation="receipt",raw=raw,createdAt=1,state="sending")
        db.queue().insert(row); db.close()
        db = Room.databaseBuilder(context, QueueDatabase::class.java, name).build()
        db.queue().recoverSending()
        assertEquals(raw, db.queue().all().single().raw)
        assertEquals("pending", db.queue().all().single().state)
        db.close(); context.deleteDatabase(name)
    }
    @Test fun structuredOutcomeDoesNotTreatRejectionAsSuccess() {
        assertEquals("rejected", ScanOutcome.state(200, JSONObject().put("rejected", true)))
        assertEquals("duplicate", ScanOutcome.state(200, JSONObject().put("duplicate", true)))
        assertEquals("saved", ScanOutcome.state(200, JSONObject().put("scan", JSONObject())))
        assertEquals("verified", ScanOutcome.state(200, JSONObject().put("scan", JSONObject()).put("validated", true)))
        assertEquals("action", ScanOutcome.state(409, JSONObject()))
    }
}

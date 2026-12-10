package ru.gistrueapi.warehouse

import android.app.Activity
import android.content.Intent
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.TextView
import androidx.room.Room
import androidx.test.platform.app.InstrumentationRegistry
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Assume.assumeTrue
import org.junit.Test
import java.net.ServerSocket
import java.util.Collections
import java.util.UUID

class CodeInspectionTest {
    private fun caps()=JSONObject().put("protocol",1).put("min_apk",1).put("queue_owner","native")
        .put("discovery_protocol",1).put("environment","test").put("mode","mock")
    private fun answer()=JSONObject().put("verdict","ok").put("api_checked",true)
        .put("product_name","ТЕСТОВЫЙ ТОВАР").put("quantity_in_pack",60).put("status","INTRODUCED")
        .put("ours",true).put("our_org_name","Тестовая организация")

    @Test fun exactPayloadAndOnlyTheOriginalReadEndpoint() {
        val calls=mutableListOf<Pair<String,JSONObject?>>()
        val inspector=CodeInspection(InspectionTransport { path,body ->
            calls.add(path to body); HttpResult(200,if(body==null) caps() else answer())
        },true)
        val raw=" 01AbC\u001d21xY\u001d93\"\\+/=Ж "
        repeat(2) { assertEquals("60 шт.",inspector.check(raw).quantity) }
        assertEquals(listOf("/api/warehouse/mobile/capabilities","/api/scan","/api/warehouse/mobile/capabilities","/api/scan"),calls.map { it.first })
        calls.filter { it.second!=null }.forEach { (_,body) ->
            assertEquals(raw,body!!.getString("code")); assertEquals(1,body.length())
        }
    }

    @Test fun wrongEnvironmentStopsBeforeSendingAnyCode() {
        val calls=mutableListOf<String>()
        val inspector=CodeInspection(InspectionTransport { path,_ ->
            calls.add(path);HttpResult(200,caps().put("environment","office").put("mode","live"))
        },true)
        assertThrows(IllegalStateException::class.java) { inspector.check("not-to-be-sent") }
        assertEquals(listOf("/api/warehouse/mobile/capabilities"),calls)
    }

    @Test fun missingQuantityAndUnverifiedSuccessAreNotInvented() {
        assertEquals("0 шт.",CodeInspectionResult.from(answer().put("quantity_in_pack",0)).quantity)
        assertEquals("Количество: нет данных",CodeInspectionResult.from(answer().put("quantity_in_pack",JSONObject.NULL)).quantity)
        assertEquals("NEW_STATUS",CodeInspectionResult.from(answer().put("verdict","warning").put("status","NEW_STATUS")).status)
        assertThrows(IllegalArgumentException::class.java) { CodeInspectionResult.from(answer().put("api_checked",false)) }
        assertThrows(IllegalArgumentException::class.java) { CodeInspectionResult.from(answer().put("verdict","unknown")) }
    }

    @Test fun nativeBroadcastCheckLeavesQueueAndSavedDocumentsUntouched() {
        assumeTrue(BuildConfig.HOME_TEST)
        val instrumentation=InstrumentationRegistry.getInstrumentation()
        val context=instrumentation.targetContext
        val preferences=context.getSharedPreferences("installation",0)
        val keys=listOf("origin","channel","action","extra","suffix")
        val beforeSettings=keys.associateWith { preferences.getString(it,null) }
        val requests=Collections.synchronizedList(mutableListOf<Pair<String,JSONObject?>>())
        val server=ServerSocket(0,4,java.net.InetAddress.getByName("127.0.0.1"))
        server.soTimeout=15000
        var serverFailure: Throwable?=null
        val worker=Thread {
            try {
                repeat(2) {
                    server.accept().use { socket ->
                        socket.soTimeout=10000
                        val input=socket.getInputStream().buffered()
                        fun line(): String {
                            val bytes=java.io.ByteArrayOutputStream()
                            while(true) { val c=input.read(); if(c<0 || c==10) break; if(c!=13) bytes.write(c) }
                            return bytes.toString("UTF-8")
                        }
                        val path=line().split(' ')[1];var length=0
                        while(true) { val header=line();if(header.isEmpty()) break
                            if(header.startsWith("Content-Length:",true)) length=header.substringAfter(':').trim().toInt()
                        }
                        val payload=ByteArray(length);var offset=0
                        while(offset<length) { val n=input.read(payload,offset,length-offset);check(n>0);offset+=n }
                        val body=if(length==0) null else JSONObject(String(payload,Charsets.UTF_8))
                        requests.add(path to body)
                        val response=(if(path.endsWith("capabilities")) caps() else answer()).toString().toByteArray(Charsets.UTF_8)
                        socket.getOutputStream().apply {
                            write("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: ${response.size}\r\nConnection: close\r\n\r\n".toByteArray(Charsets.US_ASCII))
                            write(response);flush()
                        }
                    }
                }
            } catch(error: Throwable) { serverFailure=error }
        }
        val action="ru.gistrueapi.warehouse.INSPECTION_TEST.${UUID.randomUUID()}"
        var activity: Activity?=null
        var db: QueueDatabase?=null
        try {
            preferences.edit().putString("origin","http://127.0.0.1:${server.localPort}").putString("channel","broadcast")
                .putString("action",action).putString("extra","barcode").putString("suffix","none").commit()
            worker.start()
            activity=instrumentation.startActivitySync(Intent(context,MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            fun find(view: View,label: String): TextView? {
                if(view is TextView && view.text.toString().equals(label,true)) return view
                if(view is ViewGroup) for(i in 0 until view.childCount) find(view.getChildAt(i),label)?.let { return it }
                return null
            }
            fun awaitText(label: String): TextView {
                val deadline=System.currentTimeMillis()+10000
                while(System.currentTimeMillis()<deadline) {
                    var found: TextView?=null
                    instrumentation.runOnMainSync { found=find(activity!!.window.decorView,label) }
                    if(found!=null) return found!!
                    Thread.sleep(50)
                }
                error("Missing UI text: $label")
            }
            val open=awaitText("Проверка кода")
            db=Room.databaseBuilder(context,QueueDatabase::class.java,"warehouse.db").build()
            val queueBefore=db.queue().all();val documentsBefore=db.queue().tasks()
            instrumentation.runOnMainSync { (open as Button).performClick() }
            awaitText("Сканируйте КМ или введите код вручную")
            val raw="010460123456789021aBc\u001d93\"\\+/=Ж"
            context.sendBroadcast(Intent(action).setPackage(context.packageName).putExtra("barcode",raw))
            awaitText("ТЕСТОВЫЙ ТОВАР");awaitText("60 шт.");awaitText("В обороте")
            worker.join(1000);serverFailure?.let { throw AssertionError("Local read server failed",it) }
            assertEquals(listOf("/api/warehouse/mobile/capabilities","/api/scan"),requests.map { it.first })
            assertEquals(raw,requests[1].second!!.getString("code"))
            assertEquals(1,requests[1].second!!.length())
            assertEquals(queueBefore,db.queue().all());assertEquals(documentsBefore,db.queue().tasks())
        } finally {
            activity?.let { instrumentation.runOnMainSync { it.finish() } };db?.close();server.close();worker.join(1000)
            val editor=preferences.edit();beforeSettings.forEach { (key,value) -> if(value==null) editor.remove(key) else editor.putString(key,value) };editor.commit()
        }
    }
}

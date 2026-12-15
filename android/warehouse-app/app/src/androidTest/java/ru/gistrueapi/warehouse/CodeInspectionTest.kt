package ru.gistrueapi.warehouse

import android.app.Activity
import android.content.Intent
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.widget.Button
import android.widget.EditText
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
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class CodeInspectionTest {
    private fun caps()=JSONObject().put("protocol",1).put("min_apk",1).put("queue_owner","native")
        .put("discovery_protocol",1).put("environment","test").put("mode","mock")
    private fun answer()=JSONObject().put("verdict","ok").put("api_checked",true)
        .put("pn","M-123").put("product_name","ТЕСТОВЫЙ ТОВАР").put("quantity_in_pack",60).put("status","INTRODUCED")
        .put("ours",true).put("our_org_name","Тестовая организация")

    @Test fun exactPayloadAndOnlyTheOriginalReadEndpoint() {
        val calls=mutableListOf<Pair<String,JSONObject?>>()
        val inspector=CodeInspection(InspectionTransport { path,body ->
            calls.add(path to body);HttpResult(200,if(body==null)caps() else answer())
        },true)
        val raw=" 01AbC\u001d21xY\u001d93\"\\+/=Ж "
        repeat(2) { assertEquals("ТЕСТОВЫЙ ТОВАР",inspector.check(raw).body.getString("product_name")) }
        assertEquals(listOf("/api/warehouse/mobile/capabilities","/api/scan","/api/warehouse/mobile/capabilities","/api/scan"),calls.map {it.first})
        calls.filter {it.second!=null}.forEach {(_,body)->assertEquals(raw,body!!.getString("code"));assertEquals(1,body.length())}
    }
    @Test fun wrongEnvironmentStopsBeforeSendingAnyCode() {
        val calls=mutableListOf<String>()
        val inspector=CodeInspection(InspectionTransport {path,_->calls.add(path);HttpResult(200,caps().put("environment","office"))},true)
        assertThrows(IllegalStateException::class.java) {inspector.check("not-to-be-sent")}
        assertEquals(listOf("/api/warehouse/mobile/capabilities"),calls)
    }
    @Test fun originalResponseIsReturnedWithoutASecondVerdictRenderer() {
        val original=answer().put("quantity_in_pack",JSONObject.NULL).put("status","NEW_STATUS").put("extra_from_original_module","preserved")
        val inspector=CodeInspection(InspectionTransport {_,body->HttpResult(if(body==null)200 else 422,if(body==null)caps() else original)},true)
        val result=inspector.check("raw");assertEquals(422,result.status);assertSame(original,result.body)
    }
    @Test fun broadcastUsesExistingModuleWithoutManualInputOrDocumentWrites() {
        assumeTrue(BuildConfig.HOME_TEST)
        val inst=InstrumentationRegistry.getInstrumentation();val context=inst.targetContext
        val prefs=context.getSharedPreferences("installation",0)
        val keys=listOf("origin","channel","action","extra","suffix")
        val before=keys.associateWith {prefs.getString(it,null)}
        val requests=Collections.synchronizedList(mutableListOf<Pair<String,JSONObject?>>())
        val server=ServerSocket(0,8,java.net.InetAddress.getByName("127.0.0.1"));server.soTimeout=1000
        val running=AtomicBoolean(true);var failure:Throwable?=null
        val worker=Thread {
            while(running.get()) try {
                server.accept().use {socket ->
                    socket.soTimeout=10000;val input=socket.getInputStream().buffered()
                    fun line():String {val bytes=java.io.ByteArrayOutputStream();while(true){val c=input.read();if(c<0||c==10)break;if(c!=13)bytes.write(c)};return bytes.toString("UTF-8")}
                    val first=line();if(first.isEmpty())return@use
                    val path=first.split(' ')[1];var length=0
                    while(true){val header=line();if(header.isEmpty())break;if(header.startsWith("Content-Length:",true))length=header.substringAfter(':').trim().toInt()}
                    val payload=ByteArray(length);var offset=0
                    while(offset<length){val n=input.read(payload,offset,length-offset);check(n>0);offset+=n}
                    val body=if(length==0)null else JSONObject(String(payload,Charsets.UTF_8));requests.add(path to body)
                    val response=(when(path){"/api/warehouse/mobile/capabilities"->caps();"/api/scan"->answer();else->JSONObject().put("mode","mock").put("build_id","inspection-test").put("organizations",org.json.JSONArray()).put("trueapi",JSONObject().put("state","ok"))}).toString().toByteArray(Charsets.UTF_8)
                    socket.getOutputStream().apply {write("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: ${response.size}\r\nConnection: close\r\n\r\n".toByteArray(Charsets.US_ASCII));write(response);flush()}
                }
            } catch(e:java.net.SocketTimeoutException) { } catch(e:Throwable) {if(running.get())failure=e}
        }
        val action="ru.gistrueapi.warehouse.INSPECTION_TEST.${UUID.randomUUID()}"
        var activity:Activity?=null;var db:QueueDatabase?=null
        fun find(v:View,label:String):TextView? {
            if(v is TextView && v.text.toString().equals(label,true))return v
            if(v is ViewGroup)for(i in 0 until v.childCount)find(v.getChildAt(i),label)?.let{return it};return null
        }
        fun awaitText(label:String):TextView {
            repeat(150){var found:TextView?=null;inst.runOnMainSync{found=find(activity!!.window.decorView,label)};if(found!=null)return found!!;Thread.sleep(100)}
            error("Missing text: $label")
        }
        fun web(v:View):ScanOnlyWebView? {if(v is ScanOnlyWebView)return v;if(v is ViewGroup)for(i in 0 until v.childCount)web(v.getChildAt(i))?.let{return it};return null}
        fun js(script:String):String {
            val done=CountDownLatch(1);var result=""
            inst.runOnMainSync {web(activity!!.window.decorView)!!.evaluateJavascript(script){result=it;done.countDown()}}
            assertTrue(done.await(5,TimeUnit.SECONDS));return result
        }
        try {
            prefs.edit().putString("origin","http://127.0.0.1:${server.localPort}").putString("channel","broadcast").putString("action",action).putString("extra","barcode").putString("suffix","none").commit()
            worker.start();activity=inst.startActivitySync(Intent(context,MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            db=Room.databaseBuilder(context,QueueDatabase::class.java,"warehouse.db").build()
            val queue=db.queue().all();val documents=db.queue().tasks()
            val button=awaitText("Проверка кода");inst.runOnMainSync{(button as Button).performClick()}
            // pageReady keeps a test marker in the host. The scan hint now lives in WebView.
            awaitText("ТЕСТ")
            assertEquals("true",js("!!window.ScanScreen && !!window.NativeInspection"))
            inst.runOnMainSync {
                val view=web(activity!!.window.decorView)!!
                assertNull(view.onCreateInputConnection(EditorInfo()))
                assertFalse(view.onCheckIsTextEditor())
                assertTrue(activity!!.window.attributes.flags and WindowManager.LayoutParams.FLAG_ALT_FOCUSABLE_IM != 0)
            }
            assertEquals("true",js("document.title==='Честный ЗНАК' && getComputedStyle(document.querySelector('.scan-box')).display==='none' && getComputedStyle(document.querySelector('.tabbar')).display==='none'"))
            js("document.getElementById('scan-input').value='MANUAL';document.getElementById('scan-input').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));true")
            Thread.sleep(150);assertTrue(requests.none {it.first=="/api/scan"})
            val raw=" 010460123456789021aBc\u001d93\"\\+/=Ж "
            context.sendBroadcast(Intent(action).setPackage(context.packageName).putExtra("barcode",raw))
            var shown=false
            repeat(150){if(!shown && js("document.getElementById('scan-result').innerText.includes('ТЕСТОВЫЙ ТОВАР')")=="true")shown=true;if(!shown)Thread.sleep(100)}
            assertTrue("Original module did not render the result",shown)
            assertEquals("true",js("""(()=>{
              const screen=document.querySelector('.scan-screen[data-kind="good"]');
              return !!screen && screen.innerText.includes('Проверено') &&
                screen.innerText.includes('M-123') && screen.innerText.includes('60 шт.') && screen.offsetHeight===innerHeight;
            })()"""))
            failure?.let {throw AssertionError("Read server failed",it)}
            val writes=requests.filter {it.second!=null};assertEquals(listOf("/api/scan"),writes.map{it.first})
            assertEquals(raw,writes.single().second!!.getString("code"));assertEquals(1,writes.single().second!!.length())
            assertEquals(queue,db.queue().all());assertEquals(documents,db.queue().tasks())
            inst.runOnMainSync {activity!!.onBackPressed()}
            val settings=awaitText("Настройки и диагностика");inst.runOnMainSync{(settings as Button).performClick()}
            inst.waitForIdleSync()
            var activePrompt:android.view.accessibility.AccessibilityNodeInfo?=null
            val promptDeadline=System.currentTimeMillis()+10000
            while(System.currentTimeMillis()<promptDeadline) {
                val root=inst.uiAutomation.rootInActiveWindow
                if(root!=null && root.findAccessibilityNodeInfosByText("Продолжить").isNotEmpty()) {activePrompt=root;break}
                Thread.sleep(100)
            }
            assertNotNull("PIN dialog did not become accessible",activePrompt)
            val prompt=activePrompt!!
            fun editors(v:android.view.accessibility.AccessibilityNodeInfo):Int =
                (if(v.className=="android.widget.EditText")1 else 0)+(0 until v.childCount).sumOf {i->v.getChild(i)?.let{editors(it)} ?: 0}
            assertEquals(0,editors(prompt))
            for(digit in 0..9)assertTrue(prompt.findAccessibilityNodeInfosByText(digit.toString()).isNotEmpty())
        } finally {
            activity?.let{inst.runOnMainSync{it.finish()}};db?.close();running.set(false);server.close();worker.join(2000)
            val editor=prefs.edit();before.forEach{(k,v)->if(v==null)editor.remove(k) else editor.putString(k,v)};editor.commit()
        }
    }
}

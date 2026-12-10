package ru.gistrueapi.warehouse

import android.content.Intent
import android.view.View
import android.view.ViewGroup
import android.webkit.WebView
import android.widget.Button
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.test.runner.lifecycle.ActivityLifecycleMonitorRegistry
import androidx.test.runner.lifecycle.Stage
import org.junit.Assert.*
import org.junit.Assume.assumeTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.json.JSONObject
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** Optional real backend test. CI still runs Room/outcome tests without a backend. */
@RunWith(AndroidJUnit4::class)
class PilotIntegrationTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private fun descendants(view: View): List<View> = listOf(view) +
        if (view is ViewGroup) (0 until view.childCount).flatMap { descendants(view.getChildAt(it)) } else emptyList()
    private fun waitFor(timeout: Long=30000, condition: () -> Boolean) {
        val until=System.currentTimeMillis()+timeout
        while(System.currentTimeMillis()<until) { if(condition()) return; Thread.sleep(150) }
        fail("Pilot condition timed out")
    }
    private fun js(view: WebView, expression: String): String {
        val latch=CountDownLatch(1); var result=""
        instrumentation.runOnMainSync { view.evaluateJavascript(expression) { result=it;latch.countDown() } }
        assertTrue(latch.await(5,TimeUnit.SECONDS));return result
    }
    private fun openTask(base: String, id: String): Pair<MainActivity,WebView> {
        val context=instrumentation.targetContext
        context.getSharedPreferences("installation",0).edit().putString("origin",base).putString("channel","broadcast")
            .putString("name","ПИЛОТ S55").putString("action","ru.gistrueapi.warehouse.SCAN").putString("extra","barcode").commit()
        val activity=instrumentation.startActivitySync(Intent(context,MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) as MainActivity
        waitFor {
            var clicked=false
            instrumentation.runOnMainSync { descendants(activity.window.decorView).filterIsInstance<Button>().firstOrNull { it.text.toString()=="Сборка отгрузки" }?.let { it.performClick();clicked=true } }
            clicked
        }
        var view: WebView?=null
        waitFor { instrumentation.runOnMainSync { view=descendants(activity.window.decorView).filterIsInstance<WebView>().firstOrNull() };view!=null }
        instrumentation.runOnMainSync { view!!.loadUrl("$base/warehouse?kind=shipment&doc=$id") }
        waitFor { js(view!!,"!!window.WarehouseMobile && !document.getElementById('document').hidden && !document.getElementById('wh-scan').disabled")=="true" }
        Thread.sleep(600)
        return activity to view!!
    }
    @Test fun prepareOpticalPilot() {
        val args=InstrumentationRegistry.getArguments()
        assumeTrue(args.getString("pilotPhase")=="optical")
        val pair=openTask(args.getString("pilotOrigin")!!,args.getString("pilotDocument")!!)
        // Test runner exits afterwards. Keep the task displayed for the employee.
        assertTrue(js(pair.second,"!!window.WarehouseMobile")=="true")
    }
    @Test fun homeScanDiscoversTaskAndAddsOriginalCode() {
        val args=InstrumentationRegistry.getArguments()
        assumeTrue(args.getString("pilotPhase")=="discover")
        val base=args.getString("pilotOrigin")!!;val id=args.getString("pilotDocument")!!
        val raw=String(android.util.Base64.decode(args.getString("pilotCode"),android.util.Base64.NO_WRAP),Charsets.UTF_8)
        val context=instrumentation.targetContext
        context.getSharedPreferences("installation",0).edit().putString("origin",base).putString("channel","broadcast")
            .putString("action","ru.gistrueapi.warehouse.SCAN").putString("extra","barcode").commit()
        val before=Api(base,"discovery-test").json("/api/warehouse/documents/$id").body.getJSONArray("scans").length()
        val number=Api(base,"discovery-test").json("/api/warehouse/documents/$id").body.getString("number")
        for(command in listOf("input keyevent KEYCODE_WAKEUP", "wm dismiss-keyguard")) {
            android.os.ParcelFileDescriptor.AutoCloseInputStream(instrumentation.uiAutomation.executeShellCommand(command)).use { it.readBytes() }
        }
        Thread.sleep(1500) // Finish keyguard transition before starting the tested Activity.
        val activity=instrumentation.startActivitySync(Intent(context,MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)) as MainActivity
        var view: WebView?=null
        try {
            waitFor {
                var home=false
                instrumentation.runOnMainSync {
                    home=activity.hasWindowFocus() && descendants(activity.window.decorView).filterIsInstance<Button>().any { it.text=="Приёмка" }
                    if(home)activity.window.addFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                }
                home
            }
            Thread.sleep(500)
            val flags=listOf("foreground","homeVisible","nativeDialogOpen").associateWith { name ->
                MainActivity::class.java.getDeclaredField(name).apply { isAccessible=true }.getBoolean(activity)
            }
            assertTrue("Home scanner lifecycle: $flags", flags["foreground"]==true && flags["homeVisible"]==true && flags["nativeDialogOpen"]==false)
            val scanner=MainActivity::class.java.getDeclaredField("adapter").apply { isAccessible=true }.get(activity)
            assertNotNull("No scanner adapter on native home", scanner)
            val receiver=MertechBroadcastAdapter::class.java.getDeclaredField("receiver").apply { isAccessible=true }.get(scanner)
            assertNotNull("Native home receiver was stopped", receiver)
            // Deliver from an external UID, like Barcode Utility, rather than
            // the instrumentation target's own app context during startup.
            val quoted="'"+raw.replace("'","'\"'\"'")+"'"
            val command="am broadcast -a ru.gistrueapi.warehouse.SCAN -p ${context.packageName} --es barcode $quoted"
            android.os.ParcelFileDescriptor.AutoCloseInputStream(instrumentation.uiAutomation.executeShellCommand(command)).use { it.readBytes() }
            try {
                waitFor(10000) { instrumentation.runOnMainSync { view=descendants(activity.window.decorView).filterIsInstance<WebView>().firstOrNull() };view!=null }
            } catch(error: AssertionError) {
                var texts=""
                instrumentation.runOnMainSync { texts=descendants(activity.window.decorView).filterIsInstance<android.widget.TextView>().take(8).joinToString(" | ") { it.text.toString() } }
                val adapterState=(scanner as MertechBroadcastAdapter).let { "received=${it.receivedCount} missing=${it.missingPayloadCount}" }
                var resumed=emptyList<String>()
                instrumentation.runOnMainSync { resumed=ActivityLifecycleMonitorRegistry.getInstance().getActivitiesInStage(Stage.RESUMED).map { it.javaClass.simpleName+":"+(it===activity) } }
                throw AssertionError("Home scan did not open lookup: $adapterState resumed=$resumed target=${context.packageName} $texts",error)
            }
            waitFor {
                var loaded=false
                instrumentation.runOnMainSync { loaded=view!!.progress==100 }
                loaded
            }
            waitFor { js(view!!,"!!document.querySelector('[data-found-index]')")=="true" }
            assertTrue(js(view!!,"document.getElementById('document').hidden")=="true")
            assertEquals(before,Api(base,"discovery-test").json("/api/warehouse/documents/$id").body.getJSONArray("scans").length())
            js(view!!,"[...document.querySelectorAll('[data-found-index]')].find(b=>b.textContent.includes(${JSONObject.quote(number)})).click()")
            waitFor { js(view!!,"WarehouseMobile.rows.some(r=>['saved','verified'].includes(r.state))")=="true" }
            val after=Api(base,"discovery-test").json("/api/warehouse/documents/$id").body.getJSONArray("scans")
            assertEquals(before+1,after.length())
            assertTrue((0 until after.length()).any { after.getJSONObject(it).getString("raw_code")==raw })
            assertEquals("true",js(view!!,"document.getElementById('list-pagination').hidden"))
        } finally { instrumentation.runOnMainSync { activity.finish() } }
    }
    @Test fun persistQueueBeforeForceStop() {
        val args=InstrumentationRegistry.getArguments()
        assumeTrue(args.getString("pilotPhase")=="persist")
        val id=args.getString("pilotDocument")!!
        val raw=String(android.util.Base64.decode(args.getString("pilotCode"),android.util.Base64.NO_WRAP),Charsets.UTF_8)
        val (activity,view)=openTask(args.getString("pilotOrigin")!!,id)
        try {
            instrumentation.targetContext.sendBroadcast(Intent("ru.gistrueapi.warehouse.SCAN").setPackage(instrumentation.targetContext.packageName).putExtra("barcode",raw))
            waitFor { js(view,"WarehouseMobile.rows.some(r=>r.state==='pending' && r.attempts>0)")=="true" }
            assertEquals("0",js(view,"Object.keys(localStorage).filter(k=>k.startsWith('warehouse-pending-v1-')).length"))
        } finally { instrumentation.runOnMainSync { activity.finish() } }
    }
    @Test fun recoveredQueueRequiresExplicitSelection() {
        val args=InstrumentationRegistry.getArguments()
        assumeTrue(args.getString("pilotPhase")=="recover")
        val id=args.getString("pilotDocument")!!
        val base=args.getString("pilotOrigin")!!
        val context=instrumentation.targetContext
        val activity=instrumentation.startActivitySync(Intent(context,MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) as MainActivity
        try {
            Thread.sleep(1200)
            assertEquals(0,Api(base,"pilot-test").json("/api/warehouse/documents/$id").body.getJSONArray("scans").length())
            var clicked=false
            waitFor { instrumentation.runOnMainSync { descendants(activity.window.decorView).filterIsInstance<Button>().firstOrNull { it.text.toString().startsWith("Продолжить:") && it.text.toString().contains("TEST-NETWORK") }?.let { it.performClick();clicked=true } };clicked }
            waitFor { Api(base,"pilot-test").json("/api/warehouse/documents/$id").body.getJSONArray("scans").length()==1 }
        } finally { instrumentation.runOnMainSync { activity.finish() } }
    }
    @Test fun recreatedActivityRebindsOneScanner() {
        val args=InstrumentationRegistry.getArguments()
        assumeTrue(args.getString("pilotPhase")=="recreate")
        val base=args.getString("pilotOrigin")!!;val id=args.getString("pilotDocument")!!
        val raw=String(android.util.Base64.decode(args.getString("pilotCode"),android.util.Base64.NO_WRAP),Charsets.UTF_8)
        val context=instrumentation.targetContext
        val number=Api(base,"pilot-test").json("/api/warehouse/documents/$id").body.getString("number")
        val before=Api(base,"pilot-test").json("/api/warehouse/documents/$id").body.getJSONArray("scans").length()
        val (old,_)=openTask(base,id)
        instrumentation.runOnMainSync { old.recreate() }
        var current: MainActivity?=null
        waitFor { instrumentation.runOnMainSync { current=ActivityLifecycleMonitorRegistry.getInstance().getActivitiesInStage(Stage.RESUMED).filterIsInstance<MainActivity>().firstOrNull { it!==old } }; current!=null }
        try {
            var clicked=false
            waitFor { instrumentation.runOnMainSync { descendants(current!!.window.decorView).filterIsInstance<Button>().firstOrNull { it.text.toString().startsWith("Продолжить:") && it.text.toString().contains(number) }?.let { it.performClick();clicked=true } };clicked }
            var view: WebView?=null
            waitFor { instrumentation.runOnMainSync { view=descendants(current!!.window.decorView).filterIsInstance<WebView>().firstOrNull() };view!=null }
            waitFor { js(view!!,"!!window.WarehouseMobile && !document.getElementById('document').hidden && !document.getElementById('wh-scan').disabled")=="true" }
            Thread.sleep(500)
            context.sendBroadcast(Intent("ru.gistrueapi.warehouse.SCAN").setPackage(context.packageName).putExtra("barcode",raw))
            waitFor { Api(base,"pilot-test").json("/api/warehouse/documents/$id").body.getJSONArray("scans").length()==before+1 }
            Thread.sleep(700)
            assertEquals(before+1,Api(base,"pilot-test").json("/api/warehouse/documents/$id").body.getJSONArray("scans").length())
        } finally { instrumentation.runOnMainSync { current?.finish() } }
    }
    @Test fun broadcastToRoomToServerWithoutJavascriptQueue() {
        val args=InstrumentationRegistry.getArguments()
        val base=args.getString("pilotOrigin")
        assumeTrue(base!=null && args.getString("pilotPhase")==null)
        val id=args.getString("pilotDocument")!!
        val raw=String(android.util.Base64.decode(args.getString("pilotCode"),android.util.Base64.NO_WRAP),Charsets.UTF_8)
        val context=instrumentation.targetContext
        context.getSharedPreferences("installation",0).edit().putString("origin",base).putString("channel","broadcast")
            .putString("name","ПИЛОТ S55").putString("action","ru.gistrueapi.warehouse.SCAN").putString("extra","barcode").commit()
        val activity=instrumentation.startActivitySync(Intent(context,MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) as MainActivity
        try {
            waitFor {
                var clicked=false
                instrumentation.runOnMainSync { descendants(activity.window.decorView).filterIsInstance<Button>().firstOrNull { it.text.toString()=="Сборка отгрузки" }?.let { it.performClick();clicked=true } }
                clicked
            }
            var view: WebView?=null
            waitFor { instrumentation.runOnMainSync { view=descendants(activity.window.decorView).filterIsInstance<WebView>().firstOrNull() };view!=null }
            instrumentation.runOnMainSync { view!!.loadUrl("$base/warehouse?kind=shipment&doc=$id") }
            waitFor { js(view!!,"!!window.WarehouseMobile && !document.getElementById('document').hidden && !document.getElementById('wh-scan').disabled")=="true" }
            Thread.sleep(600)
            val rowsBefore=js(view!!,"WarehouseMobile.rows.length")
            val attack=JSONObject().put("v",1).put("type","enqueue").put("data",JSONObject().put("raw",raw)).toString()
            js(view!!,"(()=>{const f=document.createElement('iframe');f.src='/api/status';f.onload=()=>f.contentWindow.WarehouseHost?.postMessage(${JSONObject.quote(attack)});document.body.append(f);return true;})()")
            Thread.sleep(500)
            assertEquals(rowsBefore,js(view!!,"WarehouseMobile.rows.length"))
            assertEquals("true",js(view!!,"(()=>{const f=document.createElement('iframe');f.src='data:text/html,untrusted';document.body.append(f);return true;})()"))
            context.sendBroadcast(Intent("ru.gistrueapi.warehouse.SCAN").setPackage(context.packageName).putExtra("barcode",raw))
            waitFor { Api(base!!,"pilot-test").json("/api/warehouse/documents/$id").body.optJSONArray("scans")?.length()==1 }
            val data=Api(base!!,"pilot-test").json("/api/warehouse/documents/$id").body
            assertEquals(raw,data.getJSONArray("scans").getJSONObject(0).getString("raw_code"))
            assertEquals("0",js(view!!,"Object.keys(localStorage).filter(k=>k.startsWith('warehouse-pending-v1-')).length"))
            // A deliberate repeated scan is delivered again and is a server duplicate.
            Thread.sleep(2000)
            context.sendBroadcast(Intent("ru.gistrueapi.warehouse.SCAN").setPackage(context.packageName).putExtra("barcode",raw))
            waitFor { js(view!!,"WarehouseMobile.rows.some(r=>r.state==='duplicate')")=="true" }
            assertEquals(1,Api(base,"pilot-test").json("/api/warehouse/documents/$id").body.getJSONArray("scans").length())
        } finally { instrumentation.runOnMainSync { activity.finish() } }
    }
}

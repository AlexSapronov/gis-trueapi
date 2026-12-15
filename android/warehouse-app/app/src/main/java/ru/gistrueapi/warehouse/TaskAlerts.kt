package ru.gistrueapi.warehouse

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.*
import android.media.AudioAttributes
import android.os.*
import androidx.core.content.ContextCompat
import java.util.concurrent.Executors

/** While the kiosk sleeps, compare only active task IDs. Never wake the display. */
class TaskAlerts(private val activity: MainActivity, private val origin: () -> String,
                 private val device: () -> String, private val show: (String) -> Boolean) {
    private val main = Handler(Looper.getMainLooper())
    private val worker = Executors.newSingleThreadExecutor()
    private val power = activity.getSystemService(PowerManager::class.java)
    private val alarm = activity.getSystemService(AlarmManager::class.java)
    private val prefs = activity.getSharedPreferences("installation", Context.MODE_PRIVATE)
    private val poll = activity.packageName + ".TASK_POLL"
    private val alarmIntent = PendingIntent.getBroadcast(activity, 71,
        Intent(poll).setPackage(activity.packageName), PendingIntent.FLAG_IMMUTABLE)
    private var asleep = false
    private var closed = false
    private var generation = 0
    private var server = ""
    private var known: Set<String>? = null
    private val waiting = linkedMapOf<String, String>()
    private val deliver = object : Runnable {
        override fun run() {
            if (closed || asleep || !power.isInteractive || waiting.isEmpty()) return
            val message = waiting.values.take(4).joinToString("\n") +
                if (waiting.size > 4) "\nЕщё: ${waiting.size - 4}" else ""
            if (show(message)) waiting.clear() else main.postDelayed(this, 1500)
        }
    }

    private val receiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            when (intent.action) {
                Intent.ACTION_SCREEN_OFF -> {
                    if (!enabled()) return
                    asleep = true
                    generation++
                    // Snapshot on lock, so existing work never causes a new alert.
                    fetch(baseline = true)
                    schedule()
                }
                poll -> if (asleep && !power.isInteractive && enabled()) {
                    fetch(baseline = false)
                    schedule()
                }
                Intent.ACTION_SCREEN_ON -> wake()
            }
        }
    }
    init {
        val filter = IntentFilter(Intent.ACTION_SCREEN_OFF)
        filter.addAction(Intent.ACTION_SCREEN_ON)
        filter.addAction(poll)
        ContextCompat.registerReceiver(activity, receiver, filter, ContextCompat.RECEIVER_NOT_EXPORTED)
    }

    private fun enabled() = origin().isNotEmpty() && !prefs.getBoolean("androidMaintenance", false) &&
        (KioskPolicy.managed(activity) || (BuildConfig.HOME_TEST && BuildConfig.DEBUG && prefs.contains("name")))

    private fun schedule() {
        // Inexact alarm, plus a fresh comparison on wake even if Android deferred it.
        alarm.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP,
            SystemClock.elapsedRealtime() + 60000, alarmIntent)
    }

    private fun wake() {
        if (!asleep) return
        asleep = false
        alarm.cancel(alarmIntent)
        if (enabled()) fetch(baseline = false)
    }

    fun resumed() {
        if (power.isInteractive()) wake()
        if (!asleep && enabled() && known == null) fetch(baseline = true)
    }

    private fun fetch(baseline: Boolean) {
        val host = origin()
        val epoch = generation
        worker.execute {
            try {
                val api = Api(ServerPolicy.origin(host, BuildConfig.HOME_TEST), device())
                val response = api.json("/api/warehouse/mobile/active-tasks", timeoutMs = 4000)
                val data = response.body
                if (response.status != 200 || data.getString("environment") !=
                    (if (BuildConfig.HOME_TEST) "test" else "office")) return@execute
                if (BuildConfig.HOME_TEST && data.getString("mode") != "mock") return@execute
                val key = host + "/" + data.getString("instance_id")
                val rows = data.getJSONArray("tasks")
                val tasks = linkedMapOf<String, String>()
                for (i in 0 until rows.length()) {
                    val row = rows.getJSONObject(i)
                    val kind = if (row.getString("kind") == "receipt") "Приёмка" else "Сборка"
                    tasks[row.getString("id")] = "$kind № " + row.getString("number").take(60)
                }
                main.post {
                    if (closed || epoch != generation || host != origin() || !enabled()) return@post
                    if (key != server) { server = key; known = null; waiting.clear() }
                    waiting.keys.retainAll(tasks.keys)
                    val fresh = if (baseline) emptySet() else tasks.keys - (known ?: tasks.keys)
                    known = tasks.keys.toSet()
                    if (fresh.isNotEmpty()) {
                        fresh.forEach { waiting[it] = tasks.getValue(it) }
                        vibrate()
                    }
                    if (!asleep && !baseline) deliver.run()
                }
            } catch (_: Exception) {
                // No service while asleep is normal. Keep the last successful snapshot.
                main.post { if (!closed && epoch == generation && !asleep && !baseline) deliver.run() }
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun vibrate() {
        val motor = activity.getSystemService(Vibrator::class.java)
        val attributes = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_NOTIFICATION).build()
        if (motor.hasVibrator()) motor.vibrate(VibrationEffect.createWaveform(longArrayOf(0,180,140,180), -1), attributes)
    }

    fun close() {
        closed = true
        main.removeCallbacks(deliver)
        activity.unregisterReceiver(receiver)
        alarm.cancel(alarmIntent)
        worker.shutdownNow()
    }
}

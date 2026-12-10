package ru.gistrueapi.warehouse

import android.content.*
import android.os.Build

interface ScannerAdapter { fun start(receive: (String) -> Unit); fun stop(); val channel: String }

/** Custom action/key configured in Barcode Utility, not guessed vendor defaults. */
class MertechBroadcastAdapter(private val context: Context, private val action: String,
                              private val dataKey: String, private val suffix: String = "") : ScannerAdapter {
    override val channel = "MERTECH Broadcast (профиль требует проверки S55)"
    private var receiver: BroadcastReceiver? = null
    var receivedCount = 0
        private set
    var missingPayloadCount = 0
        private set
    override fun start(receive: (String) -> Unit) {
        if (receiver != null) return
        require(action.isNotBlank() && dataKey.isNotBlank())
        val r = object : BroadcastReceiver() {
            override fun onReceive(c: Context, intent: Intent) {
                if (intent.action != action) return
                receivedCount++
                // Official custom broadcast example uses String extra. No guessed byte encoding.
                val raw = intent.getStringExtra(dataKey) ?: run { missingPayloadCount++; return }
                receive(TransportSuffix.remove(raw, suffix))
            }
        }
        if (Build.VERSION.SDK_INT >= 33) context.registerReceiver(r, IntentFilter(action), Context.RECEIVER_EXPORTED)
        else @Suppress("UnspecifiedRegisterReceiverFlag") context.registerReceiver(r, IntentFilter(action))
        receiver = r
    }
    override fun stop() { receiver?.let { context.unregisterReceiver(it) }; receiver = null }
}

class EmulatorScannerAdapter : ScannerAdapter {
    override val channel = "Эмулятор"
    private var receive: ((String) -> Unit)? = null
    override fun start(receive: (String) -> Unit) { this.receive = receive }
    override fun stop() { receive = null }
    fun inject(raw: String) { receive?.invoke(raw) }
}

object TransportSuffix {
    fun remove(raw: String, suffix: String): String =
        if (suffix.isNotEmpty() && raw.endsWith(suffix)) raw.dropLast(suffix.length) else raw
}

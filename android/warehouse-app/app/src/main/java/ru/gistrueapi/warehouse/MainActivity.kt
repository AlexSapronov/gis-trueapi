package ru.gistrueapi.warehouse

import android.app.*
import android.content.*
import android.graphics.Color
import android.net.Uri
import android.os.*
import android.text.InputType
import android.view.*
import android.webkit.*
import android.widget.*
import androidx.core.content.FileProvider
import androidx.room.Room
import androidx.webkit.*
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.Executors

/** Foreground-only scanner and one serialized Room/HTTP queue owner. */
class MainActivity : Activity() {
    private val io = Executors.newSingleThreadExecutor()
    private val inspectionIo = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    private val restoreKiosk = Runnable { if (!foreground) KioskPolicy.restoreForeground(this) }
    private val prefs by lazy { getSharedPreferences("installation", MODE_PRIVATE) }
    private val db by lazy { Room.databaseBuilder(applicationContext, QueueDatabase::class.java, "warehouse.db").build() }
    private val dao by lazy { db.queue() }
    private val device by lazy { prefs.getString("id", null) ?: UUID.randomUUID().toString().also { prefs.edit().putString("id", it).commit() } }
    @Volatile private var origin = ""
    @Volatile private var instance = ""
    @Volatile private var task: JSONObject? = null
    @Volatile private var allowed = false
    @Volatile private var foreground = false
    @Volatile private var ready = false
    private var web: WebView? = null
    private var reply: JavaScriptReplyProxy? = null
    private var adapter: ScannerAdapter? = null
    private var queueText: TextView? = null
    private var homeVisible = false
    @Volatile private var inspectionVisible = false
    private var inspectionBusy = false
    private var inspectionLastRaw = ""
    private var inspectionStatus: TextView? = null
    private var inspectionResult: LinearLayout? = null
    private var inspectionCheck: Button? = null
    private var inspectionRetry: Button? = null
    private var nativeDialogOpen = false
    private var lookupReady = false
    private var pendingLookup: String? = null
    @Volatile private var screenGeneration = 0
    private var resumedTask: String? = null
    private var keyboard = StringBuilder()
    private var keyboardDevice = -1
    private val tick = object : Runnable {
        override fun run() { if (foreground && ready) io.execute { drain() }; main.postDelayed(this, 2000) }
    }
    private fun diagnostic(event: String) {
        if (BuildConfig.DEBUG) android.util.Log.d("WarehouseDiag", "$event foreground=$foreground ready=$ready home=$homeVisible dialog=$nativeDialogOpen generation=$screenGeneration")
    }

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        if (KioskPolicy.managed(this)) prefs.edit().putBoolean("androidMaintenance", false).commit()
        window.decorView.systemUiVisibility = View.SYSTEM_UI_FLAG_FULLSCREEN
        origin = prefs.getString("origin", null) ?: BuildConfig.OFFICE_HTTP_ORIGIN.also {
            if (it.isNotEmpty()) prefs.edit().putString("origin", it).commit()
        }
        io.execute { dao.recoverSending(); runOnUiThread { home() } }
        main.post(tick)
    }
    override fun onResume() { super.onResume(); main.removeCallbacks(restoreKiosk); KioskPolicy.begin(this); foreground = true; diagnostic("resume"); startScanner() }
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        this.intent = intent
        if (KioskPolicy.managed(this)) prefs.edit().putBoolean("androidMaintenance", false).commit()
    }
    override fun onPause() {
        foreground = false; allowed = false; ready = false; adapter?.stop(); keyboard.clear()
        diagnostic("pause")
        super.onPause()
        if (KioskPolicy.managed(this)) main.postDelayed(restoreKiosk, 400)
    }
    override fun onRestart() { super.onRestart(); home("Подтвердите продолжение после возврата") }
    override fun onDestroy() { screenGeneration++; clearInspection(); main.removeCallbacks(tick); main.removeCallbacks(restoreKiosk); adapter?.stop(); destroyWeb(); io.shutdown(); inspectionIo.shutdownNow(); super.onDestroy() }

    private fun layout(): LinearLayout = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(16, 12, 16, 12); setBackgroundColor(Color.WHITE) }
    private fun text(parent: LinearLayout, value: String): TextView = TextView(this).also { it.text = value; it.textSize = 17f; it.setTextColor(Color.BLACK); it.setPadding(0, 8, 0, 8); parent.addView(it) }
    private fun button(parent: LinearLayout, title: String, action: () -> Unit) { parent.addView(Button(this).apply { text = title; minHeight = 56; setOnClickListener { action() } }) }
    private fun info(value: String) { runOnUiThread { Toast.makeText(this, value, Toast.LENGTH_LONG).show() } }
    private fun nativeStatus(value: String) { runOnUiThread { queueText?.text = (if (BuildConfig.HOME_TEST) "ТЕСТ · " else "") + value } }
    private fun api() = Api(origin, device)
    private fun destroyWeb() {
        reply = null
        val previous=web;web=null
        if(previous!=null) {
            previous.stopLoading()
            (previous.parent as? ViewGroup)?.removeView(previous)
            previous.removeAllViews()
            previous.destroy()
        }
    }

    private fun home(note: String = "Сканируйте КМ — найдём задания для этого товара. Или выберите операцию.") {
        clearInspection()
        screenGeneration++; homeVisible = true; lookupReady = false; pendingLookup = null; queueText = null
        ready = false; allowed = false; task = null; resumedTask = null; adapter?.stop(); destroyWeb()
        diagnostic("home")
        window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        val root = layout(); val scroll=ScrollView(this);scroll.addView(root);setContentView(scroll)
        text(root, if (BuildConfig.HOME_TEST) "ТЕСТ · склад · только mock" else "Склад")
        text(root, prefs.getString("name", "ТСД") ?: "ТСД")
        text(root, note)
        if (origin.isEmpty()) text(root, "Сначала настройте сервер")
        button(root, "Проверка кода") { openInspection() }
        button(root, "Приёмка") { connect("receipt", null) }
        button(root, "Сборка отгрузки") { connect("shipment", null) }
        button(root, "Сохранённая очередь") { showQueue() }
        button(root, "Настройки и диагностика") { unlockSettings() }
        startScanner()
        io.execute {
            val saved = dao.tasks().filter { it.origin == origin }
            val rows = dao.all().filter { it.state in setOf("pending", "sending", "action", "rejected") }
            runOnUiThread {
                if (homeVisible && web == null && !ready) {
                    text(root, if (rows.isEmpty()) "Несохранённых сканов нет" else "Незавершённых сканов: ${rows.size}. Выберите задание для продолжения.")
                    saved.filter { s -> rows.any { it.document == s.document && it.origin == s.origin && it.instance == s.instance } }.forEach { s ->
                        val d = JSONObject(s.snapshot)
                        button(root, "Продолжить: ${d.optString("number")} · ${if (s.operation == "receipt") "приёмка" else "сборка"}") { connect(s.operation, s.document) }
                    }
                }
            }
        }
    }

    private fun clearInspection() {
        inspectionVisible=false; inspectionBusy=false; inspectionLastRaw=""
        inspectionStatus=null; inspectionResult=null; inspectionCheck=null; inspectionRetry=null
    }

    private fun openInspection() {
        if(origin.isEmpty()) { unlockSettings(); return }
        screenGeneration++; clearInspection(); adapter?.stop(); destroyWeb()
        homeVisible=false; ready=false; allowed=false; task=null; lookupReady=false; pendingLookup=null
        inspectionVisible=true; queueText=null
        val root=layout(); root.isFocusableInTouchMode=true
        val scroll=ScrollView(this); scroll.addView(root); setContentView(scroll)
        button(root,"В меню") { home() }
        text(root,"Проверка кода").textSize=22f
        text(root,"Только информация. Код не добавляется в документы.")
        inspectionStatus=text(root,"Сканируйте КМ или введите код вручную")
        val input=EditText(this).apply {
            hint="Код для проверки"; setSingleLine(true); isSaveEnabled=false
            inputType=InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            importantForAutofill=View.IMPORTANT_FOR_AUTOFILL_NO
        }
        root.addView(input)
        inspectionCheck=Button(this).apply {
            text="Проверить"; minHeight=56
            setOnClickListener {
                val raw=input.text.toString()
                if(raw.isEmpty()) info("Сначала считайте или введите код") else {
                    input.text.clear(); root.requestFocus()
                    (getSystemService(INPUT_METHOD_SERVICE) as android.view.inputmethod.InputMethodManager).hideSoftInputFromWindow(input.windowToken,0)
                    inspectCode(raw)
                }
            }
            root.addView(this)
        }
        inspectionResult=LinearLayout(this).apply { orientation=LinearLayout.VERTICAL; root.addView(this) }
        inspectionRetry=Button(this).apply {
            text="Повторить проверку"; minHeight=56; isEnabled=false
            setOnClickListener { if(inspectionLastRaw.isNotEmpty()) inspectCode(inspectionLastRaw) }
            root.addView(this)
        }
        root.requestFocus(); startScanner()
    }

    private fun inspectCode(raw: String) {
        if(!inspectionVisible || !foreground || raw.isEmpty()) return
        if(inspectionBusy) { info("Проверка ещё идёт. Дождитесь результата и повторите сканирование."); return }
        inspectionBusy=true; inspectionLastRaw=raw
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        inspectionCheck?.isEnabled=false; inspectionRetry?.isEnabled=false
        inspectionResult?.removeAllViews(); inspectionStatus?.text="Проверяем код…"
        val generation=screenGeneration; val server=origin
        inspectionIo.execute {
            if(!inspectionVisible || generation!=screenGeneration) return@execute
            val result=runCatching {
                val selected=ServerPolicy.origin(server,BuildConfig.HOME_TEST)
                CodeInspection(Api(selected,device),BuildConfig.HOME_TEST).check(raw)
            }
            runOnUiThread {
                if(!inspectionVisible || generation!=screenGeneration || isDestroyed) return@runOnUiThread
                window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                inspectionBusy=false; inspectionCheck?.isEnabled=true; inspectionRetry?.isEnabled=true
                val panel=inspectionResult ?: return@runOnUiThread
                result.onSuccess { value ->
                    inspectionStatus?.text="Сканируйте следующий код"
                    val color=when(value.verdict) { "ok" -> Color.rgb(20,125,67); "warning" -> Color.rgb(148,98,0); else -> Color.rgb(179,38,30) }
                    text(panel,value.title).apply { textSize=22f; setTextColor(color) }
                    if(value.product.isNotEmpty()) text(panel,value.product).textSize=20f
                    text(panel,value.quantity).textSize=24f
                    if(value.status.isNotEmpty()) text(panel,value.status)
                    if(value.owner.isNotEmpty()) text(panel,value.owner)
                    if(value.message.isNotEmpty()) text(panel,value.message).setTextColor(color)
                    if(value.details.isNotEmpty()) button(panel,"Подробнее") {
                        nativeDialogOpen=true; adapter?.stop()
                        AlertDialog.Builder(this).setTitle("Данные кода").setMessage(value.details)
                            .setPositiveButton("Закрыть",null)
                            .setOnDismissListener { nativeDialogOpen=false; startScanner() }.show()
                    }
                }.onFailure { error ->
                    inspectionStatus?.text="Проверка не выполнена. Код не сохранён; можно повторить."
                    val message=when(error) {
                        is java.net.SocketTimeoutException -> "Истекло время ожидания. Проверьте сеть и повторите проверку."
                        is java.io.IOException -> "Нет связи с сервером. Подключитесь к рабочему Wi-Fi и повторите проверку."
                        else -> error.message ?: "Не удалось проверить код. Повторите сканирование."
                    }
                    text(panel,message).setTextColor(Color.rgb(179,38,30))
                }
            }
        }
    }

    private fun connect(operation: String, document: String?, scan: String? = null) {
        if (origin.isEmpty()) { unlockSettings(); return }
        val generation = ++screenGeneration
        homeVisible = false; adapter?.stop()
        diagnostic("connect")
        io.execute {
            try {
                origin = ServerPolicy.origin(origin, BuildConfig.HOME_TEST)
                val r = api().json("/api/warehouse/mobile/capabilities")
                if (r.status == 404 || (r.status == 200 && !ServerPolicy.compatible(r.body, BuildConfig.HOME_TEST))) {
                    runOnUiThread { if (screenGeneration == generation) home("Сервер несовместим с этой версией приложения. Обновите сервер и проверьте тестовый/рабочий режим. Очередь сохранена.") }
                    return@execute
                }
                check(r.status == 200) { "Сервер недоступен" }
                instance = r.body.getString("instance_id")
                UUID.fromString(instance)
                runOnUiThread {
                    if (screenGeneration == generation) {
                        pendingLookup = scan; resumedTask = document; openWeb(operation, document)
                    }
                }
            } catch (error: Exception) {
                diagnostic("connection failed: ${error.javaClass.simpleName}")
                runOnUiThread { if (screenGeneration == generation) home("Нет связи или несовместимое окружение. Очередь сохранена. Проверьте сервер и повторите сканирование.") }
            }
        }
    }

    @Suppress("SetJavaScriptEnabled")
    private fun openWeb(operation: String, document: String?) {
        destroyWeb()
        homeVisible = false; lookupReady = false
        val root = layout(); setContentView(root)
        val bar = LinearLayout(this)
        fun navigation(title: String, action: () -> Unit) {
            bar.addView(Button(this).apply {
                text = title; textSize = 14f; minHeight = (48 * resources.displayMetrics.density).toInt()
                setOnClickListener { action() }
            }, LinearLayout.LayoutParams(0, -2, 1f))
        }
        navigation("Операции") { home() }
        navigation("Очередь") { showQueue() }
        root.addView(bar)
        queueText = text(root, (if (BuildConfig.HOME_TEST) "ТЕСТ · " else "") + "Загружаем рабочую страницу…").apply {
            textSize=12f; setPadding(0,0,0,4); maxLines=2
        }
        val view = WebView(this); web = view
        if (BuildConfig.DEBUG) WebView.setWebContentsDebuggingEnabled(true)
        root.addView(view, LinearLayout.LayoutParams(-1, 0, 1f))
        view.settings.apply {
            javaScriptEnabled = true; domStorageEnabled = true; allowFileAccess = false
            allowContentAccess = false; mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            setSupportMultipleWindows(false); javaScriptCanOpenWindowsAutomatically = false
            cacheMode = WebSettings.LOAD_NO_CACHE
        }
        CookieManager.getInstance().setAcceptThirdPartyCookies(view, false)
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            home("Обновите Android System WebView: безопасный bridge не поддерживается"); return
        }
        WebViewCompat.addWebMessageListener(view, "WarehouseHost", setOf(origin)) { sourceView, message, source, isMain, proxy ->
            if (sourceView !== web || !isMain || !ServerPolicy.sameOrigin(source.toString(), origin)) return@addWebMessageListener
            reply = proxy
            try { handle(JSONObject(message.data ?: "{}")) } catch (_: Exception) { info("Сообщение приложения не распознано") }
        }
        view.webViewClient = object : WebViewClient() {
            override fun onPageFinished(v: WebView, url: String) {
                if (BuildConfig.DEBUG) android.util.Log.d("WarehouseDiag", "page finished; width=${v.width}; height=${v.height}")
            }
            override fun shouldOverrideUrlLoading(v: WebView, r: WebResourceRequest): Boolean {
                val u = r.url
                if (!ServerPolicy.sameOrigin(u.toString(), origin)) return true
                if (u.path?.endsWith(".pdf") == true) { download(u.toString()); return true }
                return r.isForMainFrame && u.path != "/warehouse"
            }
            override fun onReceivedError(v: WebView, r: WebResourceRequest, error: WebResourceError) {
                if (r.isForMainFrame) home("Соединение прервано. Очередь сохранена на устройстве.")
            }
            override fun onReceivedSslError(v: WebView, handler: SslErrorHandler, error: android.net.http.SslError) { handler.cancel() }
            override fun onRenderProcessGone(v: WebView, detail: RenderProcessGoneDetail): Boolean {
                home("WebView остановлен. Очередь сохранена. Выберите задание заново.")
                return true
            }
        }
        view.setDownloadListener { url, _, _, _, _ -> download(url) }
        view.loadUrl(origin + "/warehouse?kind=" + operation + (if (operation.isEmpty()) "&lookup=all" else "") + (document?.let { "&doc=$it" } ?: ""))
        ready = true; startScanner()
        diagnostic("web opened")
        main.postDelayed({
            if (web === view && !lookupReady) home("Рабочая страница не загрузилась. Очередь сохранена. Повторите подключение; если ошибка повторяется, обновите Android System WebView.")
        }, 15000)
    }

    private fun emit(type: String, body: JSONObject = JSONObject()) {
        val packet = body.put("v", 1).put("type", type).toString()
        runOnUiThread { reply?.postMessage(packet) }
    }
    private fun handle(m: JSONObject) {
        if (m.optInt("v") != 1) return
        val d = m.optJSONObject("data") ?: JSONObject()
        when (m.optString("type")) {
            "lookup-ready" -> {
                lookupReady = true
                if (task == null) nativeStatus("Сканируйте КМ или выберите задание")
                pendingLookup?.let { pendingLookup = null; emit("lookup", JSONObject().put("raw", it)) }
            }
            "hello" -> emit("hello", JSONObject().put("device", device).put("name", prefs.getString("name", "ТСД")).put("instance", instance))
            "context" -> {
                val next = d.optJSONObject("document")
                task = next
                allowed = d.optBoolean("allowed") && foreground && ready
                if (next != null) {
                    val saved = SavedTask("$instance/${next.getString("id")}", origin, instance, next.getString("id"), next.getString("kind"), next.toString())
                    io.execute { dao.saveTask(saved); publishQueue() }
                    window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                } else { window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON) }
            }
            "enqueue" -> receive(d.getString("raw"), d.optString("document").takeIf { it.isNotEmpty() })
            "retry" -> retry(d.getString("id"), d.optJSONObject("mapping"))
            "discard" -> io.execute {
                val row = dao.find(d.getString("id"))
                if (row != null && row.state in setOf("pending", "action") && row.document == task?.optString("id") && row.origin == origin && row.instance == instance) {
                    dao.update(row.copy(state="discarded", error="Сотрудник снял с отправки после сверки")); publishQueue()
                }
            }
            "queue" -> io.execute { publishQueue() }
            "download" -> download(d.getString("url"))
        }
    }

    private fun startScanner() {
        adapter?.stop()
        if (!foreground || nativeDialogOpen || (!ready && !inspectionVisible && !(homeVisible && origin.isNotEmpty()))) return
        val channel = prefs.getString("channel", "broadcast")
        adapter = if (channel == "emulator" && BuildConfig.HOME_TEST) EmulatorScannerAdapter()
        else if (channel == "broadcast") MertechBroadcastAdapter(this,
            prefs.getString("action", "ru.gistrueapi.warehouse.SCAN")!!,
            prefs.getString("extra", "barcode")!!,
            when (prefs.getString("suffix", "none")) { "crlf" -> "\r\n"; "cr" -> "\r"; "lf" -> "\n"; else -> "" }) else null
        adapter?.start { receive(it) }
        diagnostic("scanner started")
    }
    private fun receive(raw: String, selectedDocument: String? = null) {
        diagnostic("scanner event")
        if (!foreground || nativeDialogOpen || raw.isEmpty()) return
        if (inspectionVisible) { inspectCode(raw); return }
        if (homeVisible && selectedDocument == null) { connect("", null, raw); return }
        if (!ready) return
        val d = task
        if (selectedDocument != null && (d == null || d.optString("id") != selectedDocument || d.optString("status") != "active")) {
            info("Выбранное задание изменилось. КМ не добавлен; выберите активное задание заново."); return
        }
        if (d == null) {
            if (lookupReady) emit("lookup", JSONObject().put("raw", raw))
            else info("Дождитесь загрузки поиска и повторите сканирование")
            return
        }
        // An explicit document choice may save locally while its UI is busy.
        // Sending still waits for allowed=true and the normal server rules.
        if (!allowed && selectedDocument == null) { info("Скан не принят. Выполните действие на экране и повторите сканирование."); return }
        val captured = JSONObject(d.toString())
        val capturedOrigin = origin; val capturedInstance = instance
        io.execute {
            try {
                val id = UUID.randomUUID().toString()
                val request = JSONObject().put("protocol", 1).put("instance_id", capturedInstance).put("request_id", id)
                    .put("document_id", captured.getString("id")).put("operation", captured.getString("kind"))
                    .put("version", captured.getInt("version")).put("revision", captured.getInt("revision")).put("code", raw)
                val selection = captured.optJSONObject("split_selection")
                if (selection != null) request.put("selection_id", selection.getString("id"))
                dao.insert(QueuedScan(id=id, device=device, origin=capturedOrigin, instance=capturedInstance,
                    document=captured.getString("id"), operation=captured.getString("kind"), raw=raw,
                    createdAt=System.currentTimeMillis(), request=request.toString()))
                emit("local", JSONObject().put("id", id).put("document", captured.getString("id")))
                nativeStatus("Считано устройством · надёжно сохранено локально")
                publishQueue(); drain()
            } catch (_: Exception) { info("Не удалось записать скан. Повторите его после освобождения памяти.") }
        }
    }

    private fun publishQueue() {
        val rows = dao.all().filter { it.origin == origin && it.instance == instance && it.document == task?.optString("id") }
        val a = JSONArray()
        rows.forEach { a.put(JSONObject().put("id", it.id).put("state", it.state).put("error", it.error)
            .put("attempts", it.attempts).put("result", if (it.result.isEmpty()) JSONObject() else JSONObject(it.result))) }
        emit("queue", JSONObject().put("rows", a))
    }

    private var nextAttemptAt = 0L
    private fun drain() {
        val active = task?.optString("id") ?: return
        if (!foreground || !ready || !allowed || System.currentTimeMillis() < nextAttemptAt) return
        val row = dao.all().firstOrNull { it.origin == origin && it.instance == instance && it.document == active && it.state in setOf("pending", "sending", "action") } ?: return
        if (row.state != "pending" || row.attempts >= 5) return
        try {
            val transport = Api(row.origin, row.device)
            val caps = transport.json("/api/warehouse/mobile/capabilities")
            if (caps.status != 200 || !ServerPolicy.compatible(caps.body, BuildConfig.HOME_TEST) || caps.body.optString("instance_id") != row.instance) {
                dao.update(row.copy(state="action", error="Несовместимая версия, окружение или экземпляр сервера. Отправка остановлена.")); publishQueue(); return
            }
            dao.update(row.copy(state="sending", attempts=row.attempts+1)); publishQueue()
            val body = JSONObject(row.request)
            val split = body.has("selection_id")
            val response = if (split) transport.json("/api/warehouse/documents/${row.document}/split-selection", JSONObject().put("code", row.raw)
                .put("selection_id", body.getString("selection_id")).put("version", body.getInt("version")))
                else transport.json("/api/warehouse/mobile/scans", body)
            // Split operations already have durable server request IDs. Never auto retry an uncertain split.
            val state = if (split) if (response.status in 200..299) "saved" else "action" else ScanOutcome.state(response.status, response.body)
            val saved = row.copy(state=state, attempts=row.attempts+1, result=response.body.toString(),
                error=response.body.optString("message", if (response.status in 200..299) "" else "Проверьте задание и повторите явно"))
            dao.update(saved)
            nativeStatus(ScanOutcome.label(state))
            if (state != "pending") allowed = false // Wait for a fresh web scenario/context, including isolation/PN gates.
            if (state == "pending") nextAttemptAt = System.currentTimeMillis() + (2000L shl row.attempts.coerceAtMost(5))
            else nextAttemptAt = 0
            val ack = response.body.optJSONObject("mobile")
            if (ack != null && state in setOf("saved", "verified", "duplicate")) {
                // Advance only unsent children of this exact context, never a failed/uncertain request.
                db.runInTransaction {
                    dao.all().filter { it.sequence > row.sequence && it.document == row.document && it.origin == row.origin && it.instance == row.instance && it.attempts == 0 && it.state == "pending" }.forEach { following ->
                        val b = JSONObject(following.request)
                        if (b.optInt("version") == body.optInt("version") && b.optInt("revision") == body.optInt("revision")) {
                            b.put("version", ack.getInt("version")).put("revision", ack.getInt("revision"))
                            dao.update(following.copy(request=b.toString()))
                        }
                    }
                }
            }
            emit("result", JSONObject().put("id", row.id).put("document", row.document).put("state", state).put("status", response.status).put("body", response.body))
            publishQueue()
        } catch (_: Exception) {
            val split = JSONObject(row.request).has("selection_id")
            dao.update(row.copy(state=if (split) "action" else "pending", attempts=row.attempts+1,
                error=if (split) "Ответ разделения неизвестен. Сверьте состояние с сервером; автоматический повтор запрещён." else "Нет подтверждения сервера. Исходный запрос сохранён."))
            nextAttemptAt = System.currentTimeMillis() + (2000L shl row.attempts.coerceAtMost(5))
            publishQueue()
        }
    }

    private fun retry(id: String, mapping: JSONObject?) {
        val selected = task?.let { JSONObject(it.toString()) } ?: return
        io.execute {
            val row = dao.find(id) ?: return@execute
            if (row.origin != origin || row.instance != instance || row.document != selected.optString("id")) return@execute
            if (row.state !in setOf("pending", "action")) return@execute
            val b = JSONObject(row.request)
            if (row.state == "action") {
                if (b.has("selection_id")) { info("Сверьте разделение на сервере. Эту запись нельзя повторить автоматически."); return@execute }
                // Known business error means no successful receipt. New confirmation is a new request.
                b.put("request_id", UUID.randomUUID().toString()).put("version", selected.getInt("version")).put("revision", selected.getInt("revision"))
                mapping?.keys()?.forEach { key -> if (key in setOf("pn_line_id", "document_gtin", "pn_confirmed")) b.put(key, mapping.get(key)) }
            }
            dao.update(row.copy(request=b.toString(), state="pending", attempts=0, error="", result=""))
            nextAttemptAt = 0; publishQueue(); drain()
        }
    }

    private fun showQueue() {
        allowed = false; nativeDialogOpen = true; adapter?.stop()
        io.execute {
            val rows = dao.all()
            runOnUiThread {
                val contents = rows.joinToString("\n\n") { "${it.operation} · ${it.document.take(8)}\n${it.origin}\n${ScanOutcome.label(it.state)} · попыток ${it.attempts}\n${it.error}" }
                AlertDialog.Builder(this).setTitle("Очередь: ${rows.size}").setMessage(contents.ifEmpty { "Нет сохранённых сканов" })
                    .setPositiveButton("Закрыть", null)
                    .setOnDismissListener { nativeDialogOpen = false; emit("refresh"); startScanner() }.show()
            }
        }
    }

    private fun download(url: String) {
        if (!ServerPolicy.sameOrigin(url, origin)) { info("Загрузка разрешена только с выбранного сервера"); return }
        val u = Uri.parse(url)
        if (u.path?.startsWith("/api/warehouse/") != true || u.path?.endsWith(".pdf") != true) { info("Используйте серверную ссылку PDF"); return }
        io.execute {
            try {
                val c = api().connection(u.encodedPath + (u.encodedQuery?.let { "?$it" } ?: ""))
                val cookie = CookieManager.getInstance().getCookie(origin)
                if (cookie != null) c.setRequestProperty("Cookie", cookie)
                val dir = File(cacheDir, "labels").apply { mkdirs() }
                val file = File(dir, "labels-${UUID.randomUUID()}.pdf")
                try {
                    check(c.responseCode == 200 && c.contentType?.startsWith("application/pdf") == true)
                    c.inputStream.use { input -> file.outputStream().use { out ->
                        val buf = ByteArray(8192); var total = 0
                        while (true) { val n = input.read(buf); if (n < 0) break; total += n; check(total <= 25*1024*1024); out.write(buf, 0, n) }
                    } }
                } finally { c.disconnect() }
                check(java.io.DataInputStream(file.inputStream()).use { input ->
                    val header = ByteArray(5); input.readFully(header); String(header, Charsets.US_ASCII)
                } == "%PDF-")
                runOnUiThread {
                    val uri = FileProvider.getUriForFile(this, "$packageName.files", file)
                    val intent = Intent(Intent.ACTION_SEND).setType("application/pdf").putExtra(Intent.EXTRA_STREAM, uri)
                        .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    startActivity(Intent.createChooser(intent, "Просмотреть / передать на печать"))
                }
            } catch (_: Exception) { info("PDF не загружен. Проверьте доступность этикеток и приложение просмотра PDF.") }
        }
    }

    private fun pinHash(pin: String): String {
        val salt = prefs.getString("pinSalt", "") ?: ""
        val spec = javax.crypto.spec.PBEKeySpec(pin.toCharArray(), salt.toByteArray(), 120000, 256)
        return javax.crypto.SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256").generateSecret(spec).encoded.joinToString("") { "%02x".format(it) }
    }
    private fun unlockSettings() {
        allowed = false; nativeDialogOpen = true; adapter?.stop()
        val first = !prefs.contains("pin")
        val field = EditText(this).apply { inputType = InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_VARIATION_PASSWORD; hint = if (first) "Задайте PIN администратора (6+ цифр)" else "PIN администратора" }
        AlertDialog.Builder(this).setTitle(if (first) "Первичная настройка" else "Защищённые настройки").setView(field)
            .setPositiveButton("Продолжить") { _, _ ->
                val pin = field.text.toString()
                if (first && pin.length >= 6) {
                    prefs.edit().putString("pinSalt", UUID.randomUUID().toString()).commit()
                    prefs.edit().putString("pin", pinHash(pin)).commit(); settings()
                } else if (!first && MessageDigest.isEqual(pinHash(pin).toByteArray(), prefs.getString("pin", "")!!.toByteArray())) settings()
                else info("PIN не принят")
            }.setNegativeButton("Назад", null)
            .setOnDismissListener { nativeDialogOpen = false; emit("refresh"); startScanner() }.show()
    }

    private fun settings() {
        screenGeneration++; ready = false; homeVisible = false; destroyWeb(); adapter?.stop()
        val root = layout(); val scroll = ScrollView(this); scroll.addView(root); setContentView(scroll)
        text(root, "Настройки администратора · очередь остаётся на своём сервере")
        fun field(label: String, key: String, default: String): EditText {
            text(root, label); return EditText(this).also { it.setText(prefs.getString(key, default)); it.setSingleLine(true); root.addView(it) }
        }
        val url = field("URL сервера", "origin", "")
        val name = field("Имя устройства", "name", "Склад-03")
        val channel = field("Один канал: broadcast / keyboard / emulator (только ТЕСТ)", "channel", "broadcast")
        val action = field("Custom Action: задайте тот же в Barcode Utility", "action", "ru.gistrueapi.warehouse.SCAN")
        val extra = field("String Data Key: задайте тот же в Barcode Utility", "extra", "barcode")
        val suffix = field("Транспортный суффикс: none / cr / lf / crlf", "suffix", "none")
        text(root, "${Build.MANUFACTURER} ${Build.MODEL} · Android ${Build.VERSION.RELEASE}\nAPK ${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})\nКанал: ${adapter?.channel ?: "не активен"}\nID: $device\nПрофиль Broadcast требуется проверить на S55; SDK не встроен.")
        button(root, "Сохранить и вернуться к операциям") {
            try {
                val chosen = ServerPolicy.origin(url.text.toString(), BuildConfig.HOME_TEST)
                val ch = channel.text.toString()
                require(ch in setOf("broadcast", "keyboard") || (BuildConfig.HOME_TEST && ch == "emulator"))
                require(suffix.text.toString() in setOf("none", "cr", "lf", "crlf"))
                require(action.text.isNotBlank() && extra.text.isNotBlank())
                prefs.edit().putString("origin", chosen).putString("name", name.text.toString().take(64)).putString("channel", ch)
                    .putString("action", action.text.toString()).putString("extra", extra.text.toString()).putString("suffix", suffix.text.toString()).commit()
                origin = chosen; home()
            } catch (_: Exception) { info("Проверьте адрес, HTTPS/локальный IPv4, канал и суффикс") }
        }
        if (BuildConfig.HOME_TEST) {
            val raw = field("Эмулятор: точный тестовый код (для GS используйте JSON bridge-тест)", "", "")
            button(root, "Ввести тестовый код в открытом задании") { (adapter as? EmulatorScannerAdapter)?.inject(raw.text.toString()) }
        }
        button(root, "Назад") { home() }
        if (KioskPolicy.managed(this)) button(root, "Выйти в Android") {
            AlertDialog.Builder(this).setTitle("Режим администратора")
                .setMessage("Открыть меню Android? Кнопка Home, запуск «Склад» или перезагрузка возвращают рабочий режим.")
                .setPositiveButton("Выйти") { _, _ -> KioskPolicy.exitToAndroid(this) }
                .setNegativeButton("Отмена", null).show()
        }
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        // Physical keyboard fallback captures into native buffer, never focused HTML fields.
        if ((ready || homeVisible || inspectionVisible) && !nativeDialogOpen && foreground && event.deviceId != -1 && event.keyCode != KeyEvent.KEYCODE_BACK &&
            (prefs.getString("channel", "broadcast") == "keyboard" || event.unicodeChar != 0 || event.keyCode == KeyEvent.KEYCODE_ENTER)) {
            if (prefs.getString("channel", "broadcast") != "keyboard") return true
            if (event.action == KeyEvent.ACTION_DOWN) {
                if (keyboardDevice != event.deviceId) { keyboard.clear(); keyboardDevice = event.deviceId }
                if (event.keyCode == KeyEvent.KEYCODE_ENTER) {
                    val raw = keyboard.toString(); keyboard.clear(); receive(raw)
                } else if (event.unicodeChar != 0) keyboard.append(event.unicodeChar.toChar())
            }
            return true
        }
        return super.dispatchKeyEvent(event)
    }
    @Deprecated("Android Activity back callback")
    override fun onBackPressed() { home("Очередь сохранена. Выберите операцию.") }
}

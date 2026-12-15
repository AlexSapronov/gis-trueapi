package ru.gistrueapi.warehouse

import java.net.URI
import java.net.HttpURLConnection
import java.net.URL
import java.nio.charset.StandardCharsets
import org.json.JSONObject

object ServerPolicy {
    fun origin(value: String, homeTest: Boolean, officeHttpOrigin: String = BuildConfig.OFFICE_HTTP_ORIGIN): String {
        val u = URI(value)
        require(u.userInfo == null && u.query == null && u.fragment == null && (u.path.isNullOrEmpty() || u.path == "/")) { "Укажите origin без пути, пароля и параметров" }
        require(u.host != null && u.port in -1..65535 && u.port != 0)
        val normalized = "${u.scheme}://${u.host.lowercase()}" + if (u.port == -1) "" else ":${u.port}"
        val managedLan = !homeTest && officeHttpOrigin.isNotEmpty() && normalized == officeHttpOrigin && privateHost(u.host)
        require(u.scheme == "https" || (u.scheme == "http" && ((homeTest && privateHost(u.host)) || managedLan))) { "Нужен HTTPS либо точный адрес локального сервера из рабочей конфигурации" }
        return normalized
    }
    fun privateHost(host: String): Boolean {
        if (host == "localhost") return true
        val n = host.split('.').map { it.toIntOrNull() ?: return false }
        return n.size == 4 && n.all { it in 0..255 } && (n[0] == 10 || n[0] == 127 ||
            (n[0] == 192 && n[1] == 168) || (n[0] == 172 && n[1] in 16..31))
    }
    fun sameOrigin(url: String, origin: String): Boolean = try {
        val u = URI(url); val o = URI(origin)
        fun port(v: URI) = if (v.port != -1) v.port else if (v.scheme == "https") 443 else 80
        u.userInfo == null && u.scheme == o.scheme && u.host.equals(o.host, true) && port(u) == port(o)
    } catch (_: Exception) { false }
    fun compatible(c: JSONObject, homeTest: Boolean): Boolean = c.optInt("protocol") == 1 &&
        c.optInt("min_apk", Int.MAX_VALUE) <= BuildConfig.VERSION_CODE &&
        c.optString("queue_owner") == "native" &&
        c.optInt("discovery_protocol") == 1 &&
        if (homeTest) c.optString("environment") == "test" && c.optString("mode") == "mock"
        else c.optString("environment") == "office"
}

data class HttpResult(val status: Int, val body: JSONObject)
class Api(private val origin: String, private val device: String) {
    fun connection(path: String): HttpURLConnection {
        require(path.startsWith("/api/warehouse/") || path == "/api/status" || path == "/api/scan")
        return (URL(origin + path).openConnection() as HttpURLConnection).apply {
            instanceFollowRedirects = false; connectTimeout = 7000; readTimeout = 45000
            setRequestProperty("X-Warehouse-Device", device)
            setRequestProperty("Cache-Control", "no-store")
        }
    }
    fun json(path: String, body: JSONObject? = null, timeoutMs: Int = 45000): HttpResult {
        val c = connection(path).apply { readTimeout = timeoutMs; connectTimeout = minOf(7000, timeoutMs) }
        try {
            if (body != null) {
                c.requestMethod = "POST"; c.doOutput = true
                c.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                c.outputStream.use { it.write(body.toString().toByteArray(StandardCharsets.UTF_8)) }
            }
            val status = c.responseCode
            val raw = (if (status in 200..299) c.inputStream else c.errorStream)?.bufferedReader(StandardCharsets.UTF_8)?.use { it.readText() } ?: "{}"
            return HttpResult(status, try { JSONObject(raw) } catch (_: Exception) { JSONObject().put("message", "Ответ сервера не распознан") })
        } finally { c.disconnect() }
    }
}

object ScanOutcome {
    fun state(status: Int, b: JSONObject): String = when {
        status !in 200..299 -> if (status == 503 || status == 429 || status >= 500) "pending" else "action"
        b.optBoolean("rejected") -> "rejected"
        b.optBoolean("duplicate") -> "duplicate"
        !b.has("scan") -> "action"
        b.optBoolean("validated") -> "verified"
        else -> "saved"
    }
    fun label(state: String) = when (state) {
        "pending" -> "Ожидает отправки"; "sending" -> "Отправляется"
        "saved" -> "Сохранено сервером · ожидает проверки"; "verified" -> "Проверено"
        "duplicate" -> "Повтор"; "rejected" -> "Отклонено · изымите позицию"
        "discarded" -> "Снято с отправки сотрудником"; else -> "Требуется действие"
    }
}

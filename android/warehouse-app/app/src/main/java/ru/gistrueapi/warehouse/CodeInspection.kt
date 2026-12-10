package ru.gistrueapi.warehouse

import org.json.JSONObject

fun interface InspectionTransport {
    fun request(path: String, body: JSONObject?): HttpResult
}

/** The original single-code lookup. No document, Room queue, retry or mutation API. */
class CodeInspection(private val transport: InspectionTransport, private val homeTest: Boolean) {
    constructor(api: Api, homeTest: Boolean) : this(InspectionTransport { path, body -> api.json(path, body) }, homeTest)

    fun check(raw: String): CodeInspectionResult {
        require(raw.isNotEmpty()) { "Сначала считайте или введите код" }
        val caps=transport.request("/api/warehouse/mobile/capabilities", null)
        check(caps.status==200 && ServerPolicy.compatible(caps.body,homeTest)) {
            "Не удалось подключиться к подходящему серверу. Проверьте сеть и адрес сервера."
        }
        // Preserve GS, case and the entire payload; validation belongs to the original API.
        val result=transport.request("/api/scan", JSONObject().put("code",raw))
        check(result.status==200) {
            val detail=result.body.opt("detail")
            result.body.optString("message").takeIf { it.isNotBlank() }
                ?: (detail as? String)?.takeIf { it.isNotBlank() }
                ?: result.body.optJSONArray("detail")?.optJSONObject(0)?.optString("msg")?.removePrefix("Value error, ")?.takeIf { it.isNotBlank() }
                ?: "Проверка не выполнена (HTTP ${result.status}). Повторите сканирование."
        }
        return CodeInspectionResult.from(result.body)
    }
}

data class CodeInspectionResult(
    val verdict: String, val title: String, val product: String, val quantity: String,
    val status: String, val owner: String, val message: String, val details: String
) {
    companion object {
        fun from(body: JSONObject): CodeInspectionResult {
            val verdict=body.optString("verdict")
            require(verdict in setOf("ok","warning","error")) { "Ответ проверки не распознан. Повторите сканирование." }
            require(verdict=="error" || body.optBoolean("api_checked")) { "Сервер не подтвердил выполнение проверки ЧЗ." }
            fun value(key: String) = if(body.isNull(key)) "" else body.optString(key)
            val status=value("status").let { mapOf("EMITTED" to "Эмитирован", "APPLIED" to "Нанесён", "INTRODUCED" to "В обороте")[it] ?: it }
            val organization=value("our_org_name").ifEmpty { value("owner_name") }
            val ownership=if(body.isNull("ours")) "" else if(body.optBoolean("ours")) "Наш КМ" else "Чужой КМ"
            val details=listOf("GTIN" to value("gtin"), "Серийный номер" to value("serial"),
                "ИНН владельца" to value("owner_inn"), "Доп. статус" to value("status_ex"),
                "Структура кода" to (value("structure_error").ifEmpty { if(body.optBoolean("structure_valid")) "Корректна" else "Не подтверждена" }))
                .filter { it.second.isNotEmpty() }.joinToString("\n\n") { "${it.first}: ${it.second}" }
            val title=when(verdict) {
                "ok" -> "Проверка пройдена"
                "warning" -> "Требуется внимание"
                else -> if(value("error_category")=="km_not_found") "КМ не найден" else "Ошибка проверки"
            }
            return CodeInspectionResult(verdict,title,value("product_name"),
                if(body.isNull("quantity_in_pack")) "Количество: нет данных" else "${body.optString("quantity_in_pack")} шт.",
                status,listOf(ownership,organization).filter { it.isNotEmpty() }.joinToString(" · "),
                value("error_message").ifEmpty { value("verdict_message") },details)
        }
    }
}

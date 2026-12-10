package ru.gistrueapi.warehouse

import org.json.JSONObject

fun interface InspectionTransport {
    fun request(path: String, body: JSONObject?): HttpResult
}

/** The original single-code lookup. No document, Room queue, retry or mutation API. */
class CodeInspection(private val transport: InspectionTransport, private val homeTest: Boolean) {
    constructor(api: Api, homeTest: Boolean) : this(InspectionTransport { path, body -> api.json(path, body) }, homeTest)

    fun check(raw: String): HttpResult {
        require(raw.isNotEmpty()) { "Сначала считайте код" }
        val caps=transport.request("/api/warehouse/mobile/capabilities", null)
        check(caps.status==200 && ServerPolicy.compatible(caps.body,homeTest)) {
            "Не удалось подключиться к подходящему серверу. Проверьте сеть и адрес сервера."
        }
        // Preserve GS, case and the entire payload; validation belongs to the original API.
        return transport.request("/api/scan", JSONObject().put("code",raw))
    }
}

package ru.gistrueapi.warehouse

import android.content.Context
import android.net.Uri
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputConnection
import android.webkit.WebResourceResponse
import android.webkit.WebView

/** Prevent the IME independently of page markup or inputmode hints. */
class ScanOnlyWebView(context: Context) : WebView(context) {
    override fun onCheckIsTextEditor(): Boolean { super.onCheckIsTextEditor();return false }
    override fun onCreateInputConnection(outAttrs: EditorInfo): InputConnection? {super.onCreateInputConnection(outAttrs);return null}
}

/** The existing scanner HTML/CSS/JS is packaged from its source at build time. */
object InspectionPage {
    const val PATH = "/mobile/inspection"
    private val files=setOf("style.css","theme.js","scanner-focus.js","api-request.js","app.js","inspection-mobile.js","inspection-mobile.css","operator-input-lock.js", "scan-screen.js", "scan-screen.css")
    fun response(context: Context, uri: Uri): WebResourceResponse? {
        val path=uri.path ?: return null
        val asset=if(path==PATH) "inspection/index.html" else {
            if(!path.startsWith("/static/") || path.removePrefix("/static/") !in files)return null
            "inspection"+path
        }
        val mime=when {asset.endsWith(".js")->"application/javascript";asset.endsWith(".css")->"text/css";else->"text/html"}
        val bytes=context.applicationContext.assets.open(asset).use {it.readBytes()}
        return WebResourceResponse(mime,"UTF-8",200,"OK",mapOf("Cache-Control" to "no-store", "Content-Length" to bytes.size.toString(), "X-Content-Type-Options" to "nosniff"),java.io.ByteArrayInputStream(bytes))
    }
}

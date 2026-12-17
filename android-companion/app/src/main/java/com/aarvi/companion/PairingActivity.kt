package com.aarvi.companion

import android.Manifest
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody

class PairingActivity : AppCompatActivity() {

    private val httpClient = WsProtocol.buildSafeHttpClient()
    private lateinit var statusView: TextView
    private lateinit var urlInput: EditText
    private lateinit var codeInput: EditText

    private val permLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { results ->
        val summary = results.entries.joinToString { "${it.key.substringAfterLast('.')}=${it.value}" }
        statusView.text = "Permissions: $summary"
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val store = TokenStore(this)
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(40, 40, 40, 40)
        }
        statusView = TextView(this).apply {
            val cur = store.loadPairing()
            text = if (cur != null) {
                "Paired: ${cur.deviceName} -> ${cur.wsUrl}"
            } else {
                "Not paired yet. Enter laptop URL + 6-digit code or paste QR JSON."
            }
        }
        urlInput = EditText(this).apply {
            hint = "Laptop URL (e.g. http://192.168.1.50:8000) or QR JSON"
        }
        codeInput = EditText(this).apply {
            hint = "6-digit pairing code (leave blank if pasting QR JSON)"
        }
        val pairBtn = Button(this).apply {
            text = "Pair & Connect"
            setOnClickListener { pairNow() }
        }
        val permBtn = Button(this).apply {
            text = "Grant Contacts, Mic & Notifications"
            setOnClickListener { requestRuntimePermissions() }
        }
        val notifBtn = Button(this).apply {
            text = "Enable Notification Listener"
            setOnClickListener { startActivity(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)) }
        }
        val accBtn = Button(this).apply {
            text = "Enable Accessibility Bridge"
            setOnClickListener { startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) }
        }
        val dozeBtn = Button(this).apply {
            text = "Disable Battery Optimization (Doze)"
            setOnClickListener { requestBatteryOptimizationExemption() }
        }

        root.addView(statusView)
        root.addView(urlInput)
        root.addView(codeInput)
        root.addView(pairBtn)
        root.addView(permBtn)
        root.addView(notifBtn)
        root.addView(accBtn)
        root.addView(dozeBtn)

        setContentView(ScrollView(this).apply { addView(root) })

        if (store.loadPairing() != null) {
            AarviBridgeService.start(this)
        }
    }

    private fun requestBatteryOptimizationExemption() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) {
            statusView.text = "Battery optimization exemption not needed below Android 6."
            return
        }
        val pm = getSystemService(PowerManager::class.java)
        if (pm != null && pm.isIgnoringBatteryOptimizations(packageName)) {
            statusView.text = "Battery optimization already disabled for Aarvi Companion."
            return
        }
        try {
            val intent = Intent(
                Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                Uri.parse("package:$packageName"),
            )
            startActivity(intent)
        } catch (_: Exception) {
            startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
        }
    }

    private fun requestRuntimePermissions() {
        val perms = mutableListOf(
            Manifest.permission.READ_CONTACTS,
            Manifest.permission.RECORD_AUDIO,
        )
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            perms.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        permLauncher.launch(perms.toTypedArray())
    }

    private fun pairNow() {
        val rawUrlOrQr = urlInput.text.toString().trim()
        var baseUrl = rawUrlOrQr
        var code = codeInput.text.toString().trim()

        if (rawUrlOrQr.startsWith("{")) {
            try {
                val obj = WsProtocol.json.parseToJsonElement(rawUrlOrQr).jsonObject
                code = obj["code"]?.jsonPrimitive?.contentOrNull ?: code
                val ws = obj["ws_url"]?.jsonPrimitive?.contentOrNull.orEmpty()
                if (ws.isNotEmpty()) {
                    baseUrl = ws
                        .replaceFirst("wss://", "https://")
                        .replaceFirst("ws://", "http://")
                        .removeSuffix("/mobile/ws")
                }
            } catch (e: Exception) {
                statusView.text = "Invalid QR JSON: ${e.message}"
                return
            }
        }

        baseUrl = baseUrl.trimEnd('/')
        if (!WsProtocol.isAllowedHttpPairUri(baseUrl) || code.isEmpty()) {
            statusView.text = "Enter a private/Tailscale/HTTPS laptop URL and 6-digit code."
            return
        }

        val store = TokenStore(this)
        val deviceId = store.getOrCreateDeviceId()
        val deviceName = "${Build.MANUFACTURER} ${Build.MODEL}".trim()
        val payload = buildJsonObject {
            put("code", JsonPrimitive(code))
            put("device_id", JsonPrimitive(deviceId))
            put("device_name", JsonPrimitive(deviceName))
        }.toString()

        statusView.text = "Pairing..."
        Thread {
            try {
                val req = Request.Builder()
                    .url("$baseUrl/mobile/pair/complete")
                    .post(payload.toRequestBody("application/json; charset=utf-8".toMediaType()))
                    .build()
                httpClient.newCall(req).execute().use { resp ->
                    val bodyStr = resp.body?.string().orEmpty()
                    if (!resp.isSuccessful) {
                        runOnUiThread { statusView.text = "Pairing failed (${resp.code}): $bodyStr" }
                        return@use
                    }
                    val obj = WsProtocol.json.parseToJsonElement(bodyStr).jsonObject
                    val token = obj["device_token"]?.jsonPrimitive?.contentOrNull.orEmpty()
                    val wsUrl = obj["ws_url"]?.jsonPrimitive?.contentOrNull.orEmpty()
                    if (token.isEmpty() || !WsProtocol.isAllowedWsUri(wsUrl)) {
                        runOnUiThread { statusView.text = "Rejected unsafe ws_url or empty token." }
                        return@use
                    }
                    store.savePairing(PairingConfig(wsUrl, deviceId, token, deviceName))
                    runOnUiThread {
                        statusView.text = "Paired! Connecting to $wsUrl"
                        AarviBridgeService.start(this)
                    }
                }
            } catch (e: Exception) {
                runOnUiThread { statusView.text = "Pair error: ${e.message}" }
            }
        }.start()
    }
}

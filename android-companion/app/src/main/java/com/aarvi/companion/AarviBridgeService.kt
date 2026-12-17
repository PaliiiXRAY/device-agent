package com.aarvi.companion

import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.MediaPlayer
import android.os.BatteryManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.util.Base64
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.io.File
import java.util.Locale
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

class AarviBridgeService : Service(), TextToSpeech.OnInitListener {

    private val client = WsProtocol.buildSafeHttpClient(pingIntervalSeconds = 20L)

    private val handler = Handler(Looper.getMainLooper())
    private val running = AtomicBoolean(false)
    private val backoffMs = AtomicLong(1000L)

    @Volatile
    private var activeWs: WebSocket? = null

    @Volatile
    private var tts: TextToSpeech? = null

    @Volatile
    private var ttsReady = false

    private val heartbeatRunnable = object : Runnable {
        override fun run() {
            if (!running.get()) return
            sendHeartbeat()
            handler.postDelayed(this, 20_000L)
        }
    }

    override fun onCreate() {
        super.onCreate()
        instance = this
        ensureChannels()
        tts = TextToSpeech(this, this)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val fgType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE
        } else {
            0
        }
        ServiceCompat.startForeground(
            this,
            FG_NOTIFICATION_ID,
            buildStatusNotification("Connecting to Aarvi..."),
            fgType,
        )
        if (running.compareAndSet(false, true)) {
            connectLoop()
            handler.postDelayed(heartbeatRunnable, 20_000L)
        } else if (activeWs == null) {
            connectOnce()
        }
        return START_STICKY
    }

    override fun onDestroy() {
        running.set(false)
        handler.removeCallbacksAndMessages(null)
        activeWs?.close(1000, "Service stopped")
        activeWs = null
        tts?.shutdown()
        if (instance === this) {
            instance = null
        }
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onInit(status: Int) {
        if (status == TextToSpeech.SUCCESS) {
            tts?.language = Locale.US
            ttsReady = true
        }
    }

    private fun connectLoop() {
        if (!running.get()) return
        connectOnce()
    }

    private fun connectOnce() {
        val cfg = TokenStore(this).loadPairing() ?: run {
            updateForegroundText("Waiting for QR / code pairing")
            return
        }
        if (!WsProtocol.isAllowedWsUri(cfg.wsUrl)) {
            updateForegroundText("Blocked untrusted WebSocket URL")
            return
        }
        val req = Request.Builder()
            .url(cfg.wsUrl)
            .header("X-Device-Token", cfg.deviceToken)
            .header("X-Device-Id", cfg.deviceId)
            .build()

        activeWs = client.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                backoffMs.set(1000L)
                updateForegroundText("Connected to Aarvi")
                sendHeartbeat()
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                handleIncoming(text)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                if (activeWs === webSocket) activeWs = null
                scheduleReconnect()
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                if (activeWs === webSocket) activeWs = null
                updateForegroundText("Reconnecting (${t.javaClass.simpleName})")
                scheduleReconnect()
            }
        })
    }

    private fun scheduleReconnect() {
        if (!running.get()) return
        val delay = backoffMs.getAndUpdate { cur -> (cur * 2L).coerceAtMost(30_000L) }
        handler.postDelayed({ connectLoop() }, delay)
    }

    private fun sendEnvelope(env: WsEnvelope): Boolean {
        val ws = activeWs ?: return false
        return ws.send(WsProtocol.encodeEnvelope(env))
    }

    private fun sendHeartbeat() {
        val bm = getSystemService(Context.BATTERY_SERVICE) as? BatteryManager
        val battery = bm?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY)
        val km = getSystemService(Context.KEYGUARD_SERVICE) as? KeyguardManager
        val locked = km?.isKeyguardLocked ?: false
        sendEnvelope(
            WsEnvelope(
                id = UUID.randomUUID().toString(),
                type = "ping",
                payload = buildJsonObject {
                    if (battery != null && battery >= 0) put("battery_level", JsonPrimitive(battery))
                    put("locked", JsonPrimitive(locked))
                },
                ackRequired = false,
            )
        )
    }

    private fun handleIncoming(raw: String) {
        val env = try {
            WsProtocol.decodeEnvelope(raw)
        } catch (_: Exception) {
            return
        }
        when (env.type) {
            "pong", "ack" -> return
            "ui_dump" -> handleUiDump(env)
            "tap_text" -> handleTapText(env)
            "tap_id" -> handleTapId(env)
            "open_app" -> handleOpenApp(env)
            "sms_compose" -> handleSmsCompose(env)
            "dial_open" -> handleDialOpen(env)
            "contact_sync" -> handleContactSync(env)
            "approval_request" -> handleApprovalRequest(env)
            "voice_reply" -> handleVoiceReply(env)
            "token_rotate" -> handleTokenRotate(env)
            else -> if (env.ackRequired) {
                sendError(env.id, "unsupported_type", "Unsupported command: ${env.type}")
            }
        }
    }

    private fun handleTokenRotate(env: WsEnvelope) {
        val targetId = env.payload["device_id"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        val newToken = env.payload["device_token"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
        val current = TokenStore(this).loadPairing()
        if (newToken.isBlank() || (targetId.isNotBlank() && current != null && targetId != current.deviceId)) {
            if (env.ackRequired) {
                sendError(env.id, "invalid_token_rotate", "Invalid token rotation payload.")
            }
            return
        }
        TokenStore(this).updateToken(newToken)
        if (env.ackRequired) {
            sendAck(env.id, buildJsonObject { put("ok", JsonPrimitive(true)) })
        }
    }

    private fun handleUiDump(env: WsEnvelope) {
        val svc = AarviAccessibilityService.instance
        if (svc == null) {
            sendError(env.id, "accessibility_disabled", "Enable Aarvi Accessibility Service.")
            return
        }
        if (svc.isScreenLocked()) {
            sendLockedError(env.id)
            return
        }
        val texts = svc.collectVisibleTexts()
        sendAck(
            env.id,
            buildJsonObject {
                put("ok", JsonPrimitive(true))
                put("texts", JsonArray(texts.map { JsonPrimitive(it) }))
            },
        )
    }

    private fun handleTapText(env: WsEnvelope) {
        val svc = AarviAccessibilityService.instance
            ?: return sendError(env.id, "accessibility_disabled", "Enable Aarvi Accessibility Service.")
        if (svc.isScreenLocked()) return sendLockedError(env.id)
        val query = env.payload["text"]?.jsonPrimitive?.contentOrNull.orEmpty()
        val found = svc.tapByText(query)
        sendAck(
            env.id,
            buildJsonObject {
                put("ok", JsonPrimitive(true))
                put("found", JsonPrimitive(found))
                put(
                    "message",
                    JsonPrimitive(if (found) "Tapped '$query'." else "No element matching '$query' on screen."),
                )
            },
        )
    }

    private fun handleTapId(env: WsEnvelope) {
        val svc = AarviAccessibilityService.instance
            ?: return sendError(env.id, "accessibility_disabled", "Enable Aarvi Accessibility Service.")
        if (svc.isScreenLocked()) return sendLockedError(env.id)
        val resId = env.payload["resource_id"]?.jsonPrimitive?.contentOrNull.orEmpty()
        val found = svc.tapByResourceId(resId)
        sendAck(
            env.id,
            buildJsonObject {
                put("ok", JsonPrimitive(true))
                put("found", JsonPrimitive(found))
                put(
                    "message",
                    JsonPrimitive(
                        if (found) "Tapped resource-id '$resId'." else "No element with resource-id '$resId' on screen.",
                    ),
                )
            },
        )
    }

    private fun handleOpenApp(env: WsEnvelope) {
        val pkg = env.payload["package_name"]?.jsonPrimitive?.contentOrNull.orEmpty()
        PhoneActions.openApp(this, pkg).fold(
            onSuccess = { msg ->
                sendAck(env.id, buildJsonObject {
                    put("ok", JsonPrimitive(true))
                    put("message", JsonPrimitive(msg))
                })
            },
            onFailure = { err -> sendError(env.id, "open_app_failed", err.message ?: "Failed") },
        )
    }

    private fun handleSmsCompose(env: WsEnvelope) {
        val phone = env.payload["phone"]?.jsonPrimitive?.contentOrNull
            ?: env.payload["number"]?.jsonPrimitive?.contentOrNull.orEmpty()
        val text = env.payload["text"]?.jsonPrimitive?.contentOrNull.orEmpty()
        PhoneActions.openSmsComposer(this, phone, text).fold(
            onSuccess = { msg ->
                sendAck(env.id, buildJsonObject {
                    put("ok", JsonPrimitive(true))
                    put("message", JsonPrimitive(msg))
                })
            },
            onFailure = { err -> sendError(env.id, "sms_compose_failed", err.message ?: "Failed") },
        )
    }

    private fun handleDialOpen(env: WsEnvelope) {
        val phone = env.payload["phone"]?.jsonPrimitive?.contentOrNull
            ?: env.payload["number"]?.jsonPrimitive?.contentOrNull.orEmpty()
        PhoneActions.openDialer(this, phone).fold(
            onSuccess = { msg ->
                sendAck(env.id, buildJsonObject {
                    put("ok", JsonPrimitive(true))
                    put("message", JsonPrimitive(msg))
                })
            },
            onFailure = { err -> sendError(env.id, "dial_open_failed", err.message ?: "Failed") },
        )
    }

    private fun handleContactSync(env: WsEnvelope) {
        PhoneActions.readContacts(this).fold(
            onSuccess = { contacts ->
                sendAck(
                    env.id,
                    buildJsonObject {
                        put("ok", JsonPrimitive(true))
                        put(
                            "contacts",
                            buildJsonArray {
                                for (c in contacts) {
                                    add(buildJsonObject {
                                        put("name", JsonPrimitive(c.name))
                                        put("phone", JsonPrimitive(c.phone))
                                    })
                                }
                            },
                        )
                    },
                )
            },
            onFailure = { err -> sendError(env.id, "contact_sync_failed", err.message ?: "Failed") },
        )
    }

    private fun handleApprovalRequest(env: WsEnvelope) {
        val approvalId = env.payload["approval_id"]?.jsonPrimitive?.intOrNull ?: -1
        val summary = env.payload["summary"]?.jsonPrimitive?.contentOrNull
            ?: env.payload["tool"]?.jsonPrimitive?.contentOrNull
            ?: "Action requires approval"

        if (approvalId > 0) {
            val approveIntent = Intent(this, ApprovalActionReceiver::class.java).apply {
                action = "com.aarvi.companion.APPROVE_$approvalId"
                putExtra(ApprovalActionReceiver.EXTRA_APPROVAL_ID, approvalId)
                putExtra(ApprovalActionReceiver.EXTRA_DECISION, "approved")
            }
            val denyIntent = Intent(this, ApprovalActionReceiver::class.java).apply {
                action = "com.aarvi.companion.DENY_$approvalId"
                putExtra(ApprovalActionReceiver.EXTRA_APPROVAL_ID, approvalId)
                putExtra(ApprovalActionReceiver.EXTRA_DECISION, "denied")
            }
            val approvePi = PendingIntent.getBroadcast(
                this,
                approvalId * 2,
                approveIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val denyPi = PendingIntent.getBroadcast(
                this,
                approvalId * 2 + 1,
                denyIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            val notif = NotificationCompat.Builder(this, APPROVAL_CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_dialog_alert)
                .setContentTitle("Aarvi Approval Needed (#$approvalId)")
                .setContentText(summary)
                .setStyle(NotificationCompat.BigTextStyle().bigText(summary))
                .setPriority(NotificationCompat.PRIORITY_HIGH)
                .setAutoCancel(true)
                .addAction(0, "Approve", approvePi)
                .addAction(0, "Deny", denyPi)
                .build()
            nm.notify(ApprovalActionReceiver.NOTIFICATION_OFFSET + approvalId, notif)
        }
        if (env.ackRequired) {
            sendAck(env.id, buildJsonObject { put("ok", JsonPrimitive(true)) })
        }
    }

    private fun handleVoiceReply(env: WsEnvelope) {
        val text = env.payload["text"]?.jsonPrimitive?.contentOrNull.orEmpty()
        val mp3B64 = env.payload["tts_mp3_b64"]?.jsonPrimitive?.contentOrNull.orEmpty()
        if (mp3B64.isNotEmpty()) {
            var tmp: File? = null
            var mp: MediaPlayer? = null
            try {
                val bytes = Base64.decode(mp3B64, Base64.DEFAULT)
                val out = File.createTempFile("aarvi_reply_", ".mp3", cacheDir)
                tmp = out
                out.writeBytes(bytes)
                val player = MediaPlayer()
                mp = player
                player.setDataSource(out.absolutePath)
                player.setOnCompletionListener {
                    it.release()
                    out.delete()
                }
                player.setOnErrorListener { failedPlayer, _, _ ->
                    failedPlayer.release()
                    out.delete()
                    true
                }
                player.prepare()
                player.start()
                return
            } catch (_: Exception) {
                mp?.release()
                tmp?.delete()
                // Fall back to Android TextToSpeech below
            }
        }
        if (text.isNotEmpty() && ttsReady) {
            tts?.speak(text, TextToSpeech.QUEUE_FLUSH, null, UUID.randomUUID().toString())
        }
    }

    private fun sendAck(id: String, payload: kotlinx.serialization.json.JsonObject) {
        sendEnvelope(WsEnvelope(id = id, type = "ack", payload = payload, ackRequired = false))
    }

    private fun sendError(id: String, error: String, message: String) {
        sendEnvelope(
            WsEnvelope(
                id = id,
                type = "error",
                payload = buildJsonObject {
                    put("ok", JsonPrimitive(false))
                    put("error", JsonPrimitive(error))
                    put("message", JsonPrimitive(message))
                },
                ackRequired = false,
            )
        )
    }

    private fun sendLockedError(id: String) {
        sendEnvelope(
            WsEnvelope(
                id = id,
                type = "error",
                payload = buildJsonObject {
                    put("ok", JsonPrimitive(false))
                    put("locked", JsonPrimitive(true))
                    put("error", JsonPrimitive("phone_locked"))
                    put("message", JsonPrimitive("Phone is locked — unlock to continue"))
                },
                ackRequired = false,
            )
        )
    }

    private fun ensureChannels() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.createNotificationChannel(
            NotificationChannel(
                FG_CHANNEL_ID,
                "Aarvi Bridge",
                NotificationManager.IMPORTANCE_LOW,
            )
        )
        nm.createNotificationChannel(
            NotificationChannel(
                APPROVAL_CHANNEL_ID,
                "Aarvi Approvals",
                NotificationManager.IMPORTANCE_HIGH,
            )
        )
    }

    private fun buildStatusNotification(status: String): Notification {
        val openPi = PendingIntent.getActivity(
            this,
            0,
            Intent(this, PairingActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        return NotificationCompat.Builder(this, FG_CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("Aarvi Companion")
            .setContentText(status)
            .setContentIntent(openPi)
            .setOngoing(true)
            .build()
    }

    private fun updateForegroundText(status: String) {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.notify(FG_NOTIFICATION_ID, buildStatusNotification(status))
    }

    companion object {
        private const val FG_CHANNEL_ID = "aarvi_bridge"
        private const val APPROVAL_CHANNEL_ID = "aarvi_approvals"
        private const val FG_NOTIFICATION_ID = 1001

        @Volatile
        private var instance: AarviBridgeService? = null

        fun start(context: Context) {
            val intent = Intent(context, AarviBridgeService::class.java)
            ContextCompat.startForegroundService(context, intent)
        }

        fun sendNotificationEvent(packageName: String, title: String, text: String) {
            instance?.sendEnvelope(
                WsEnvelope(
                    id = UUID.randomUUID().toString(),
                    type = "notify_stream",
                    payload = buildJsonObject {
                        put("package", JsonPrimitive(packageName))
                        put("title", JsonPrimitive(title))
                        put("text", JsonPrimitive(text))
                    },
                    ackRequired = false,
                )
            )
        }

        fun sendApprovalResponse(approvalId: Int, decision: String) {
            instance?.sendEnvelope(
                WsEnvelope(
                    id = UUID.randomUUID().toString(),
                    type = "approval_response",
                    payload = buildJsonObject {
                        put("approval_id", JsonPrimitive(approvalId))
                        put("decision", JsonPrimitive(decision))
                    },
                    ackRequired = true,
                )
            )
        }

        fun sendVoiceAudio(wavBase64: String) {
            instance?.sendEnvelope(
                WsEnvelope(
                    id = UUID.randomUUID().toString(),
                    type = "voice_audio",
                    payload = buildJsonObject {
                        put("audio_b64", JsonPrimitive(wavBase64))
                    },
                    ackRequired = false,
                )
            )
        }
    }
}

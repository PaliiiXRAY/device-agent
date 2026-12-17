package com.aarvi.companion

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import okhttp3.Interceptor
import okhttp3.OkHttpClient
import java.io.IOException
import java.net.InetAddress
import java.net.URI
import java.util.concurrent.TimeUnit

@Serializable
data class WsEnvelope(
    val id: String = "",
    val type: String,
    val payload: JsonObject = buildJsonObject {},
    @SerialName("ack_required")
    val ackRequired: Boolean = false,
)

object WsProtocol {
    val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
    }

    fun encodeEnvelope(envelope: WsEnvelope): String = json.encodeToString(envelope)

    fun decodeEnvelope(raw: String): WsEnvelope = json.decodeFromString(raw)

    fun isAllowedWsUri(rawUri: String): Boolean {
        val uri = try {
            URI(rawUri.trim())
        } catch (_: Exception) {
            return false
        }
        val scheme = uri.scheme?.lowercase() ?: return false
        val host = uri.host?.lowercase()?.trim('[', ']') ?: return false
        if (scheme == "wss") return host.isNotEmpty()
        if (scheme != "ws") return false
        return isPrivateOrTailscaleHost(host)
    }

    fun isAllowedHttpPairUri(rawUri: String): Boolean {
        val uri = try {
            URI(rawUri.trim())
        } catch (_: Exception) {
            return false
        }
        val scheme = uri.scheme?.lowercase() ?: return false
        val host = uri.host?.lowercase()?.trim('[', ']') ?: return false
        if (scheme == "https") return host.isNotEmpty()
        if (scheme != "http") return false
        return isPrivateOrTailscaleHost(host)
    }

    fun isPrivateOrTailscaleHost(host: String): Boolean {
        if (host == "localhost" || host == "127.0.0.1" || host == "::1" || host.endsWith(".local")) {
            return true
        }
        val octets = host.split(".")
        if (octets.size != 4) return false
        val nums = octets.map { it.toIntOrNull() ?: return false }
        if (nums.any { it < 0 || it > 255 }) return false
        val (a, b, _, _) = nums
        if (a == 10 || a == 127) return true
        if (a == 192 && b == 168) return true
        if (a == 172 && b in 16..31) return true
        // Tailscale CGNAT 100.64.0.0/10
        if (a == 100 && b in 64..127) return true
        return false
    }

    fun buildSafeHttpClient(pingIntervalSeconds: Long = 0L): OkHttpClient {
        val builder = OkHttpClient.Builder()
            .addInterceptor(Interceptor { chain ->
                val req = chain.request()
                if (!req.isHttps) {
                    val host = req.url.host
                    val addrs = InetAddress.getAllByName(host)
                    if (addrs.isEmpty() || addrs.any { !isPrivateOrTailscaleHost(it.hostAddress.orEmpty()) }) {
                        throw IOException("Blocked cleartext request to non-LAN/Tailscale host: $host")
                    }
                }
                chain.proceed(req)
            })
        if (pingIntervalSeconds > 0L) {
            builder.readTimeout(0, TimeUnit.MILLISECONDS)
            builder.pingInterval(pingIntervalSeconds, TimeUnit.SECONDS)
        }
        return builder.build()
    }
}

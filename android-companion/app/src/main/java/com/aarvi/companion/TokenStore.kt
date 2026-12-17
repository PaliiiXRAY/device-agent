package com.aarvi.companion

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import java.util.UUID

data class PairingConfig(
    val wsUrl: String,
    val deviceId: String,
    val deviceToken: String,
    val deviceName: String,
)

class TokenStore(context: Context) {
    private val prefs: SharedPreferences by lazy {
        val masterKey = MasterKey.Builder(context.applicationContext)
            .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
            .build()
        EncryptedSharedPreferences.create(
            context.applicationContext,
            "aarvi_companion_secure_prefs",
            masterKey,
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
        )
    }

    fun savePairing(cfg: PairingConfig) {
        prefs.edit()
            .putString(KEY_WS_URL, cfg.wsUrl.trim())
            .putString(KEY_DEVICE_ID, cfg.deviceId.trim())
            .putString(KEY_DEVICE_TOKEN, cfg.deviceToken.trim())
            .putString(KEY_DEVICE_NAME, cfg.deviceName.trim())
            .apply()
    }

    fun loadPairing(): PairingConfig? {
        val wsUrl = prefs.getString(KEY_WS_URL, null)?.trim().orEmpty()
        val deviceId = prefs.getString(KEY_DEVICE_ID, null)?.trim().orEmpty()
        val token = prefs.getString(KEY_DEVICE_TOKEN, null)?.trim().orEmpty()
        val name = prefs.getString(KEY_DEVICE_NAME, "Android Companion")?.trim().orEmpty()
        if (wsUrl.isEmpty() || deviceId.isEmpty() || token.isEmpty()) return null
        return PairingConfig(wsUrl, deviceId, token, name)
    }

    fun updateToken(newToken: String) {
        prefs.edit().putString(KEY_DEVICE_TOKEN, newToken.trim()).apply()
    }

    fun getOrCreateDeviceId(): String {
        val existing = prefs.getString(KEY_DEVICE_ID, null)?.trim()
        if (!existing.isNullOrEmpty()) return existing
        val created = "android-${UUID.randomUUID().toString().take(12)}"
        prefs.edit().putString(KEY_DEVICE_ID, created).apply()
        return created
    }

    fun clear() {
        prefs.edit().clear().apply()
    }

    companion object {
        private const val KEY_WS_URL = "ws_url"
        private const val KEY_DEVICE_ID = "device_id"
        private const val KEY_DEVICE_TOKEN = "device_token"
        private const val KEY_DEVICE_NAME = "device_name"
    }
}

package com.aarvi.companion

import android.Manifest
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.service.quicksettings.Tile
import android.service.quicksettings.TileService
import android.util.Base64
import androidx.core.content.ContextCompat
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.atomic.AtomicBoolean

class VoiceTileService : TileService() {

    private val recording = AtomicBoolean(false)
    private var workerThread: Thread? = null

    override fun onStartListening() {
        super.onStartListening()
        syncTileState()
    }

    override fun onClick() {
        super.onClick()
        if (recording.get()) {
            recording.set(false)
            syncTileState()
            return
        }
        val granted = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.RECORD_AUDIO,
        ) == PackageManager.PERMISSION_GRANTED
        if (!granted) {
            qsTile?.apply {
                state = Tile.STATE_INACTIVE
                subtitle = "Grant Mic"
                updateTile()
            }
            return
        }
        recording.set(true)
        syncTileState()
        workerThread = Thread {
            val wav = captureWav(maxDurationMs = 7000L)
            recording.set(false)
            syncTileState()
            if (wav.isNotEmpty()) {
                val b64 = Base64.encodeToString(wav, Base64.NO_WRAP)
                AarviBridgeService.sendVoiceAudio(b64)
            }
        }.apply {
            isDaemon = true
            start()
        }
    }

    private fun syncTileState() {
        qsTile?.apply {
            state = if (recording.get()) Tile.STATE_ACTIVE else Tile.STATE_INACTIVE
            subtitle = if (recording.get()) "Listening..." else "Tap to talk"
            updateTile()
        }
    }

    private fun captureWav(maxDurationMs: Long): ByteArray {
        val sampleRate = 16000
        val minBuf = AudioRecord.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(3200)
        val recorder = try {
            AudioRecord(
                MediaRecorder.AudioSource.VOICE_RECOGNITION,
                sampleRate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                minBuf * 2,
            )
        } catch (_: SecurityException) {
            return ByteArray(0)
        }
        if (recorder.state != AudioRecord.STATE_INITIALIZED) {
            recorder.release()
            return ByteArray(0)
        }
        val pcmOut = ByteArrayOutputStream()
        val buf = ByteArray(minBuf)
        val deadline = System.currentTimeMillis() + maxDurationMs
        try {
            recorder.startRecording()
            while (recording.get() && System.currentTimeMillis() < deadline) {
                val read = recorder.read(buf, 0, buf.size)
                if (read > 0) {
                    pcmOut.write(buf, 0, read)
                }
            }
            recorder.stop()
        } catch (_: Exception) {
            return ByteArray(0)
        } finally {
            recorder.release()
        }
        val pcm = pcmOut.toByteArray()
        if (pcm.isEmpty()) return ByteArray(0)
        return wrapPcmAsWav(pcm, sampleRate, channels = 1, bitsPerSample = 16)
    }

    private fun wrapPcmAsWav(
        pcm: ByteArray,
        sampleRate: Int,
        channels: Int,
        bitsPerSample: Int,
    ): ByteArray {
        val byteRate = sampleRate * channels * bitsPerSample / 8
        val blockAlign = channels * bitsPerSample / 8
        val header = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN).apply {
            put("RIFF".toByteArray(Charsets.US_ASCII))
            putInt(36 + pcm.size)
            put("WAVE".toByteArray(Charsets.US_ASCII))
            put("fmt ".toByteArray(Charsets.US_ASCII))
            putInt(16)
            putShort(1.toShort())
            putShort(channels.toShort())
            putInt(sampleRate)
            putInt(byteRate)
            putShort(blockAlign.toShort())
            putShort(bitsPerSample.toShort())
            put("data".toByteArray(Charsets.US_ASCII))
            putInt(pcm.size)
        }.array()
        return header + pcm
    }
}

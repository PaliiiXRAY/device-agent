package com.aarvi.companion

import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class WsProtocolTest {

    @Test
    fun encodeAndDecodeEnvelopeRoundTripsAllowedTypes() {
        val types = listOf("ping", "notify_stream", "sms_compose", "approval_request")
        for (msgType in types) {
            val env = WsEnvelope(
                id = "msg-$msgType",
                type = msgType,
                payload = buildJsonObject {
                    put("sample", JsonPrimitive("value-$msgType"))
                },
                ackRequired = msgType != "ping",
            )
            val encoded = WsProtocol.encodeEnvelope(env)
            val decoded = WsProtocol.decodeEnvelope(encoded)
            assertEquals(env.id, decoded.id)
            assertEquals(env.type, decoded.type)
            assertEquals(env.ackRequired, decoded.ackRequired)
            assertEquals("value-$msgType", decoded.payload["sample"]?.let { (it as JsonPrimitive).content })
        }
    }

    @Test
    fun isAllowedWsUriEnforcesLanTailscaleAndWssOnly() {
        assertFalse(WsProtocol.isAllowedWsUri("ws://8.8.8.8:8000/mobile/ws"))
        assertFalse(WsProtocol.isAllowedWsUri("ws://example.com:8000/mobile/ws"))
        assertFalse(WsProtocol.isAllowedWsUri("http://192.168.1.10:8000/mobile/ws"))
        assertFalse(WsProtocol.isAllowedWsUri("ws://100.63.255.254:8000/mobile/ws"))

        assertTrue(WsProtocol.isAllowedWsUri("ws://192.168.1.10:8000/mobile/ws"))
        assertTrue(WsProtocol.isAllowedWsUri("ws://10.0.0.5:8000/mobile/ws"))
        assertTrue(WsProtocol.isAllowedWsUri("ws://172.16.5.4:8000/mobile/ws"))
        assertTrue(WsProtocol.isAllowedWsUri("ws://100.80.1.5:8000/mobile/ws"))
        assertTrue(WsProtocol.isAllowedWsUri("wss://laptop.tailnet.ts.net/mobile/ws"))
    }
}

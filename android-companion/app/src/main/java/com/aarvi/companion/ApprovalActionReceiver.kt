package com.aarvi.companion

import android.app.NotificationManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

class ApprovalActionReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val approvalId = intent.getIntExtra(EXTRA_APPROVAL_ID, -1)
        val decision = intent.getStringExtra(EXTRA_DECISION)?.trim().orEmpty()
        if (approvalId <= 0 || decision !in setOf("approved", "denied")) return

        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
        nm?.cancel(NOTIFICATION_OFFSET + approvalId)
        AarviBridgeService.sendApprovalResponse(approvalId, decision)
    }

    companion object {
        const val EXTRA_APPROVAL_ID = "approval_id"
        const val EXTRA_DECISION = "decision"
        const val NOTIFICATION_OFFSET = 4000
    }
}

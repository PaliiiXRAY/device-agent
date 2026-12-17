package com.aarvi.companion

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.ContactsContract
import androidx.core.content.ContextCompat

data class ContactEntry(val name: String, val phone: String)

object PhoneActions {
    fun openSmsComposer(context: Context, phone: String, body: String): Result<String> {
        val cleanPhone = phone.trim()
        if (cleanPhone.isEmpty()) {
            return Result.failure(IllegalArgumentException("Phone number is required."))
        }
        val intent = Intent(Intent.ACTION_SENDTO).apply {
            data = Uri.parse("smsto:${Uri.encode(cleanPhone)}")
            if (body.isNotEmpty()) {
                putExtra("sms_body", body)
            }
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        return try {
            context.startActivity(intent)
            Result.success("Opened SMS composer for $cleanPhone.")
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    fun openDialer(context: Context, phone: String): Result<String> {
        val cleanPhone = phone.trim()
        if (cleanPhone.isEmpty()) {
            return Result.failure(IllegalArgumentException("Phone number is required."))
        }
        val intent = Intent(Intent.ACTION_DIAL).apply {
            data = Uri.parse("tel:${Uri.encode(cleanPhone)}")
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        return try {
            context.startActivity(intent)
            Result.success("Opened dialer for $cleanPhone.")
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    fun openApp(context: Context, packageName: String): Result<String> {
        val pkg = packageName.trim()
        val launch = context.packageManager.getLaunchIntentForPackage(pkg)
            ?: return Result.failure(IllegalStateException("App not installed or no launcher activity: $pkg"))
        launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        return try {
            context.startActivity(launch)
            Result.success("Launched $pkg.")
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    fun readContacts(context: Context, limit: Int = 500): Result<List<ContactEntry>> {
        val granted = ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.READ_CONTACTS,
        ) == PackageManager.PERMISSION_GRANTED
        if (!granted) {
            return Result.failure(SecurityException("READ_CONTACTS permission not granted."))
        }
        val out = ArrayList<ContactEntry>()
        val seen = HashSet<Pair<String, String>>()
        val projection = arrayOf(
            ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME,
            ContactsContract.CommonDataKinds.Phone.NUMBER,
        )
        context.contentResolver.query(
            ContactsContract.CommonDataKinds.Phone.CONTENT_URI,
            projection,
            null,
            null,
            "${ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME} ASC",
        )?.use { cursor ->
            val nameIdx = cursor.getColumnIndex(ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME)
            val numIdx = cursor.getColumnIndex(ContactsContract.CommonDataKinds.Phone.NUMBER)
            while (cursor.moveToNext() && out.size < limit) {
                val name = (if (nameIdx >= 0) cursor.getString(nameIdx) else null)?.trim().orEmpty()
                val num = (if (numIdx >= 0) cursor.getString(numIdx) else null)?.trim().orEmpty()
                if (name.isEmpty() || num.isEmpty()) continue
                val key = name to num
                if (seen.add(key)) {
                    out.add(ContactEntry(name, num))
                }
            }
        }
        return Result.success(out)
    }
}

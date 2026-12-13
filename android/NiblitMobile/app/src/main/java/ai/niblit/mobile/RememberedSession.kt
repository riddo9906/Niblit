package ai.niblit.mobile

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import org.json.JSONObject
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Stores only the short-lived Client Portal bearer token and gateway origin.
 * The token is encrypted with an Android Keystore AES-GCM key; passwords are
 * never persisted. The server remains authoritative for session validity.
 */
internal class RememberedSession(context: Context) {
    private val preferences = context.getSharedPreferences("niblit_portal_session", Context.MODE_PRIVATE)
    private val alias = "niblit.portal.mobile.session.v1"
    private val transformation = "AES/GCM/NoPadding"

    data class Session(val host: String, val token: String)

    private fun keyStore() = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }

    private fun key(): SecretKey {
        val store = keyStore()
        (store.getKey(alias, null) as? SecretKey)?.let { return it }
        return KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore").run {
            init(
                KeyGenParameterSpec.Builder(
                    alias,
                    KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
                )
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .setKeySize(256)
                    .build()
            )
            generateKey()
        }
    }

    @Synchronized
    fun save(host: String, token: String, expiresInSeconds: Long) {
        require(host.startsWith("https://") && token.length in 32..256)
        require(expiresInSeconds > 0)
        val payload = JSONObject()
            .put("host", host)
            .put("token", token)
            .put("expires_at", System.currentTimeMillis() + expiresInSeconds.coerceAtMost(28800) * 1000L)
        val cipher = Cipher.getInstance(transformation)
        cipher.init(Cipher.ENCRYPT_MODE, key())
        val encrypted = cipher.doFinal(payload.toString().toByteArray(Charsets.UTF_8))
        check(
            preferences.edit()
                .putString("iv", Base64.encodeToString(cipher.iv, Base64.NO_WRAP))
                .putString("ciphertext", Base64.encodeToString(encrypted, Base64.NO_WRAP))
                .commit()
        ) { "Could not persist encrypted Niblit session" }
    }

    @Synchronized
    fun load(): Session? {
        val ciphertext = preferences.getString("ciphertext", null) ?: return null
        return try {
            val ivText = preferences.getString("iv", null) ?: error("Missing session IV")
            val iv = Base64.decode(ivText, Base64.NO_WRAP)
            val encrypted = Base64.decode(ciphertext, Base64.NO_WRAP)
            val cipher = Cipher.getInstance(transformation)
            cipher.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, iv))
            val payload = JSONObject(String(cipher.doFinal(encrypted), Charsets.UTF_8))
            val expiresAt = payload.getLong("expires_at")
            val host = payload.getString("host")
            val token = payload.getString("token")
            if (expiresAt <= System.currentTimeMillis() ||
                !host.startsWith("https://") || token.length !in 32..256) {
                clear()
                null
            } else {
                Session(host, token)
            }
        } catch (_: Exception) {
            clear()
            null
        }
    }

    @Synchronized
    fun clear() {
        preferences.edit().clear().commit()
        runCatching { keyStore().deleteEntry(alias) }
    }
}

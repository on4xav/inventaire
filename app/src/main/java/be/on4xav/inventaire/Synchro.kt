package be.on4xav.inventaire

import android.content.SharedPreferences
import android.os.Build
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder

/**
 * Envoi des saisies au serveur du Raspberry (réseau local).
 * A appeler hors du fil d'affichage.
 */
class Synchro(
    private val store: InventaireStore,
    private val prefs: SharedPreferences,
    private val decouverte: Decouverte
) {

    data class Resultat(val ok: Boolean, val message: String)

    /** Adresse saisie à la main dans ⚙ ; vide = recherche automatique. */
    fun urlManuelle(): String = prefs.getString(CLE_URL, "").orEmpty().trim().trimEnd('/')
    fun modeAuto(): Boolean = urlManuelle().isEmpty()
    fun url(): String = urlManuelle().ifEmpty { decouverte.adresse.orEmpty() }
    fun appareil(): String = prefs.getString(CLE_APPAREIL, "").orEmpty().ifBlank { Build.MODEL }

    fun envoyer(): Resultat {
        val base = url()
        if (base.isEmpty()) return Resultat(false, "recherche du Raspberry…")
        return try {
            // 1) les suppressions faites sur le téléphone
            for (id in store.suppressionsEnAttente()) {
                val code = requete("DELETE", "$base/api/saisies/${URLEncoder.encode(id, "UTF-8")}", null)
                if (code in 200..299 || code == 404) store.retirerSuppression(id)
                else return Resultat(false, "Erreur serveur $code")
            }
            // 2) les nouvelles saisies
            val aEnvoyer = store.lire().filter { !it.envoye }
            if (aEnvoyer.isNotEmpty()) {
                val saisies = JSONArray()
                aEnvoyer.forEach {
                    saisies.put(
                        JSONObject()
                            .put("id", it.id)
                            .put("date", it.date)
                            .put("reference", it.reference)
                            .put("quantite", it.quantite)
                            .put("source", it.source)
                    )
                }
                val corps = JSONObject().put("appareil", appareil()).put("saisies", saisies).toString()
                val code = requete("POST", "$base/api/saisies", corps)
                if (code !in 200..299) return Resultat(false, "Erreur serveur $code")
                store.marquerEnvoyes(aEnvoyer.map { it.id }.toSet())
            }
            Resultat(true, "OK")
        } catch (e: Exception) {
            Resultat(false, "Raspberry injoignable")
        }
    }

    private fun requete(methode: String, adresse: String, corps: String?): Int {
        val c = URL(adresse).openConnection() as HttpURLConnection
        try {
            c.requestMethod = methode
            c.connectTimeout = 3000
            c.readTimeout = 5000
            if (corps != null) {
                c.doOutput = true
                c.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                c.outputStream.use { it.write(corps.toByteArray(Charsets.UTF_8)) }
            }
            return c.responseCode
        } finally {
            c.disconnect()
        }
    }

    companion object {
        const val CLE_URL = "url_raspberry"
        const val CLE_APPAREIL = "nom_appareil"
    }
}

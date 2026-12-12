package be.on4xav.inventaire

import android.content.SharedPreferences
import android.os.Build
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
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
    fun urlManuelle(): String = completerAdresse(prefs.getString(CLE_URL, "").orEmpty())
    fun modeAuto(): Boolean = urlManuelle().isEmpty()

    /** Dernière adresse qui a répondu (affichage). */
    @Volatile private var adresseActive: String = ""
    fun url(): String = adresseActive.ifEmpty { decouverte.adresse ?: urlManuelle() }

    /**
     * Adresses à essayer, dans l'ordre : le Raspberry trouvé sur le Wi-Fi (au dépôt), puis l'adresse des réglages
     * (ex. 10.66.0.2 par le tunnel, au magasin ou à la maison). La première qui répond est utilisée :
     * le même téléphone marche partout sans changer de réglage.
     */
    private fun choisirAdresse(): String {
        val candidates = listOfNotNull(decouverte.adresse, urlManuelle().ifEmpty { null }).distinct()
        if (candidates.size <= 1) return candidates.firstOrNull().orEmpty().also { if (it.isNotEmpty()) adresseActive = it }
        // la dernière adresse qui a marché d'abord : pas d'attente inutile à chaque synchro
        val ordre = candidates.sortedBy { if (it == adresseActive) 0 else 1 }
        for (a in ordre) if (repond(a)) { adresseActive = a; return a }
        return ordre.first()
    }

    private fun repond(base: String): Boolean = try {
        val c = URL("$base/api/ping").openConnection() as HttpURLConnection
        try {
            c.connectTimeout = 2000
            c.readTimeout = 3000
            c.responseCode == 200
        } finally {
            c.disconnect()
        }
    } catch (e: Exception) {
        false
    }
    fun appareil(): String = prefs.getString(CLE_APPAREIL, "").orEmpty().ifBlank { Build.MODEL }

    fun envoyer(): Resultat {
        val base = choisirAdresse()
        if (base.isEmpty()) return Resultat(false, "recherche du Raspberry…")
        return try {
            // 0) le serveur a-t-il changé d'inventaire (stock remis à zéro, nouvel inventaire) ?
            verifierInventaire(base)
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
                            .put("emplacement", it.emplacement)
                            .put("unite", it.unite)
                            .put("par_carton", it.parCarton)
                            .put("cartons_par_gros", it.cartonsParGros)
                            .put("par_palette", it.parPalette)
                            .put("categorie", it.categorie)
                            .put("prix", it.prix)
                            .put("recomptage", it.recomptage)
                            .put("sous_pieces", it.sousPieces ?: JSONObject.NULL)
                    )
                }
                val corps = JSONObject().put("appareil", appareil()).put("saisies", saisies).toString()
                val code = requete("POST", "$base/api/saisies", corps)
                if (code !in 200..299) return Resultat(false, "Erreur serveur $code")
                store.marquerEnvoyes(aEnvoyer.map { it.id }.toSet())
            }
            // 3) les photos (seulement pour les saisies déjà reçues par le Pi)
            val recues = store.lire().filter { it.envoye }.map { it.id }.toSet()
            for (id in store.photosAEnvoyer()) {
                if (id !in recues) continue
                val code = envoyerFichier("$base/api/photos/${URLEncoder.encode(id, "UTF-8")}", store.photo(id))
                if (code in 200..299) store.marquerPhotoEnvoyee(id)
                else if (code != 404) return Resultat(false, "Erreur photo $code")
            }
            // 4) les emplacements ajoutés / supprimés sur le téléphone
            envoyerEmplacements(base)
            // 5) les fiches articles, catégories et emplacements tenus à jour sur le serveur
            recupererArticles(base)
            Resultat(true, "OK")
        } catch (e: java.net.SocketTimeoutException) {
            Resultat(false, "Raspberry injoignable : pas de réponse de $base")
        } catch (e: java.net.ConnectException) {
            Resultat(false, "Raspberry injoignable : $base refuse la connexion (serveur arrêté ?)")
        } catch (e: java.net.NoRouteToHostException) {
            Resultat(false, "Raspberry injoignable : $base introuvable sur ce Wi-Fi")
        } catch (e: java.net.UnknownHostException) {
            Resultat(false, "Raspberry injoignable : nom inconnu ($base)")
        } catch (e: java.io.IOException) {
            Resultat(false, "Raspberry injoignable ($base) : ${e.javaClass.simpleName} ${e.message.orEmpty().take(60)}")
        } catch (e: Exception) {
            // pas un problème de réseau : on montre l'erreur pour pouvoir la corriger
            Resultat(false, "Erreur de synchro : ${e.javaClass.simpleName} ${e.message.orEmpty().take(80)}")
        }
    }

    /** Nombre de saisies retirées de la liste lors de la dernière synchro (pour prévenir l'utilisateur). */
    @Volatile var saisiesArchivees = 0

    private fun lireJson(adresse: String): JSONObject? {
        val c = URL(adresse).openConnection() as HttpURLConnection
        return try {
            c.connectTimeout = 3000
            c.readTimeout = 10000
            if (c.responseCode != 200) null else JSONObject(c.inputStream.bufferedReader(Charsets.UTF_8).readText())
        } finally {
            c.disconnect()
        }
    }

    /**
     * Quand l'inventaire actif du serveur change (ou au premier passage), les saisies déjà envoyées qui ne sont
     * plus dans l'inventaire du serveur sont retirées de la liste (mises dans les archives du téléphone).
     * Les saisies pas encore envoyées sont gardées et partent dans le nouvel inventaire.
     */
    private fun verifierInventaire(base: String) {
        val ping = lireJson("$base/api/ping") ?: return
        if (!ping.has("inventaire_id")) return // ancien serveur
        val id = ping.optLong("inventaire_id")
        if (prefs.getLong(CLE_INVENTAIRE, -1L) == id) return
        val json = lireJson("$base/api/saisies/ids") ?: return
        val ids = json.optJSONArray("ids") ?: return
        val surServeur = (0 until ids.length()).map { ids.optString(it) }.toSet()
        saisiesArchivees += store.archiverAbsentes(surServeur)
        prefs.edit().putLong(CLE_INVENTAIRE, json.optLong("inventaire_id", id)).apply()
    }

    private fun envoyerEmplacements(base: String) {
        val (ajouts, suppressions) = store.emplacementsAEnvoyer()
        val corps = JSONObject()
            .put("ajouts", JSONArray(ajouts))
            .put("suppressions", JSONArray(suppressions))
            .put("sites", JSONObject(store.sites().filterKeys { it in ajouts }))
            .toString()
        if (requete("POST", "$base/api/emplacements", corps) in 200..299) store.emplacementsEnvoyes(ajouts, suppressions)
    }

    /** Récupère les fiches modifiées depuis la dernière fois (un ancien serveur sans cette page est ignoré). */
    private fun recupererArticles(base: String) {
        val depuis = prefs.getLong(CLE_VERSION_ARTICLES, 0L)
        val depuisRen = prefs.getLong(CLE_VERSION_RENOMMAGES, 0L)
        val c = URL("$base/api/articles?depuis=$depuis&renommages_depuis=$depuisRen").openConnection() as HttpURLConnection
        try {
            c.connectTimeout = 3000
            c.readTimeout = 10000
            if (c.responseCode != 200) return
            val json = JSONObject(c.inputStream.bufferedReader(Charsets.UTF_8).readText())
            val liste = json.optJSONArray("articles") ?: JSONArray()
            val fiches = (0 until liste.length()).map { i ->
                val a = liste.getJSONObject(i)
                a.optString("reference") to Fiche(
                    parCarton = a.optInt("par_carton"),
                    cartonsParGros = a.optInt("cartons_par_gros"),
                    parPalette = a.optInt("par_palette"),
                    categorie = a.optString("categorie"),
                    prix = a.optDouble("prix", 0.0),
                    nom = a.optString("nom"),
                    emplacement = a.optString("emplacement"),
                    codeBarre = a.optString("code_barre")
                )
            }.filter { it.first.isNotBlank() }
            if (fiches.isNotEmpty()) store.appliquerFichesServeur(fiches.toMap())
            json.optJSONArray("supprimes")?.let { s ->
                store.supprimerFiches((0 until s.length()).map { s.optString(it) })
            }
            json.optJSONArray("categories")?.let { cats ->
                store.synchroniserCategories((0 until cats.length()).map { cats.optString(it) })
            }
            json.optJSONArray("renommages")?.let { r ->
                val liste = (0 until r.length()).map { r.getJSONObject(it) }
                store.appliquerRenommagesEmplacements(liste.map { it.optString("ancien") to it.optString("nouveau") })
                liste.forEach { ren ->
                    if (prefs.getString(CLE_DERNIER_EMPL, "") == ren.optString("ancien"))
                        prefs.edit().putString(CLE_DERNIER_EMPL, ren.optString("nouveau")).apply()
                }
                liste.maxOfOrNull { it.optLong("id") }?.let { prefs.edit().putLong(CLE_VERSION_RENOMMAGES, it).apply() }
            }
            json.optJSONArray("recomptages")?.let { r ->
                store.enregistrerRecomptages((0 until r.length()).map { r.getJSONObject(it) }.map {
                    Recomptage(it.optInt("id"), it.optString("reference"), it.optString("emplacement"),
                        it.optString("demande"), it.optString("motif"), it.optString("site"))
                })
            }
            json.optJSONArray("emplacements")?.let { e ->
                store.appliquerEmplacementsServeur((0 until e.length()).map { e.optString(it) })
            }
            json.optJSONObject("sites")?.let { o ->   // magasin / dépôt de chaque emplacement
                store.appliquerSitesServeur(o.keys().asSequence().associateWith { o.optString(it) })
            }
            prefs.edit().putLong(CLE_VERSION_ARTICLES, json.optLong("version", depuis)).apply()
        } finally {
            c.disconnect()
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

    private fun envoyerFichier(adresse: String, f: File): Int {
        if (!f.exists()) return 404
        val c = URL(adresse).openConnection() as HttpURLConnection
        try {
            c.requestMethod = "POST"
            c.connectTimeout = 3000
            c.readTimeout = 20000
            c.doOutput = true
            c.setRequestProperty("Content-Type", "image/jpeg")
            c.setFixedLengthStreamingMode(f.length())
            c.outputStream.use { sortie -> f.inputStream().use { it.copyTo(sortie) } }
            return c.responseCode
        } finally {
            c.disconnect()
        }
    }

    companion object {
        const val CLE_URL = "url_raspberry"
        const val CLE_APPAREIL = "nom_appareil"
        const val CLE_VERSION_ARTICLES = "version_articles"
        const val CLE_VERSION_RENOMMAGES = "version_renommages"
        const val CLE_INVENTAIRE = "inventaire_serveur"

        /**
         * « 192.168.1.197 », « pi4inventaire », « pi4inventaire.local » ou « http://x:5000 » -> adresse complète.
         * Un nom sans point reçoit « .local » : c'est le Raspberry lui-même qui y répond (le routeur n'est pas
         * toujours capable de trouver un nom seul). Vide = recherche automatique.
         */
        fun completerAdresse(saisie: String): String {
            var url = saisie.trim().trimEnd('/')
            if (url.isEmpty()) return ""
            if (!url.startsWith("http://") && !url.startsWith("https://")) url = "http://$url"
            val schema = url.substringBefore("://")
            var hote = url.substringAfter("://").substringBefore('/')
            var port = ""
            if (hote.contains(':')) { port = hote.substringAfter(':'); hote = hote.substringBefore(':') }
            if (!hote.contains('.') && hote.lowercase() != "localhost") hote += ".local"
            return "$schema://${hote.lowercase()}:${port.ifEmpty { "5000" }}"
        }
        const val CLE_DERNIER_EMPL = "dernier_emplacement" // même clé que dans MainActivity
    }
}

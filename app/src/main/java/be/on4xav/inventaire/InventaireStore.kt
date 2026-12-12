package be.on4xav.inventaire

import java.io.File
import java.io.FileOutputStream
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID

data class Recomptage(val id: Int, val reference: String, val emplacement: String, val demande: String, val motif: String,
                      val site: String = "")   // magasin / depot (envoyé par le serveur)

data class Entree(
    val date: String,
    val reference: String,
    val quantite: Int,
    val source: String,                       // "code", "texte" ou "manuel"
    val id: String = UUID.randomUUID().toString(),
    val envoye: Boolean = false,              // déjà reçu par le Raspberry ?
    val emplacement: String = "",             // rayon, étagère… (vide = non précisé)
    val unite: String = PIECE,                // "palette", "gros", "carton" ou "piece"
    val parCarton: Int = 0,                   // pièces par carton (modes gros et carton)
    val sousPieces: Int? = null,              // mode pièce : sous-pièces restantes (facultatif)
    val cartonsParGros: Int = 0,              // cartons par gros carton (mode gros)
    val categorie: String = "",               // catégorie de l'article (vide = sans catégorie)
    val prix: Double = 0.0,                   // prix unitaire par pièce (0 = inconnu)
    val recomptage: Int = 0,                  // n° de la demande de recomptage satisfaite par cette saisie
    val parPalette: Int = 0                   // mode palette : colis par palette (gros cartons s'il y en a, sinon cartons)
) {
    /** Valeur du stock compté dans cette saisie. */
    fun valeur(): Double = pieces() * prix

    val estPalette get() = unite == PALETTE
    val estGros get() = unite == GROS
    val estCarton get() = unite == CARTON
    val estPiece get() = !estPalette && !estGros && !estCarton

    /** Quantité convertie en pièces. */
    fun pieces(): Int = when {
        estPalette -> quantite * parPalette * (if (cartonsParGros > 0) cartonsParGros else 1) * parCarton
        estGros -> quantite * cartonsParGros * parCarton
        estCarton -> quantite * parCarton
        else -> quantite
    }

    /** Texte court : « 2 gros cartons (480 pcs) », « 3 cartons (60 pcs) », « 7 pcs + 4 s-p ». */
    fun libelleQuantite(): String {
        val s = if (quantite > 1) "s" else ""
        return when {
            estPalette -> "$quantite palette$s (${pieces()} pcs)"
            estGros -> "$quantite gros carton$s (${pieces()} pcs)"
            estCarton -> "$quantite carton$s (${pieces()} pcs)"
            else -> "$quantite pc$s" + (sousPieces?.let { " + $it s-p" } ?: "")
        }
    }

    companion object {
        const val REMPLACE = -1                // recomptage : ce comptage remplace les précédents (même article, même emplacement)
        const val PALETTE = "palette"
        const val GROS = "gros"
        const val CARTON = "carton"
        const val PIECE = "piece"
        fun uniteValide(u: String?) = when (u) { PALETTE -> PALETTE; GROS -> GROS; CARTON -> CARTON; else -> PIECE }
    }
}

/** Fiche d'un article, retenue d'un inventaire à l'autre (comme dans un ERP). */
data class Fiche(
    val parCarton: Int = 0,
    val cartonsParGros: Int = 0,
    val parPalette: Int = 0,          // colis par palette (gros cartons s'il y en a, sinon cartons)
    val categorie: String = "",
    val prix: Double = 0.0,
    val nom: String = "",             // désignation (saisie sur le serveur)
    val emplacement: String = "",     // emplacement habituel (saisi sur le serveur)
    val codeBarre: String = ""        // code-barres de l'article (saisi ou généré sur le serveur)
)

private val formatEuros = java.text.DecimalFormat("#,##0.00", java.text.DecimalFormatSymbols(Locale.FRANCE).apply {
    groupingSeparator = ' '
})

/** 1234.5 → « 1 234,50 € » */
fun euros(v: Double): String = formatEuros.format(v) + " €"

/** 1234.5 → « 1234,50 » (pour les CSV ouverts dans Excel en français) */
fun nombreCsv(v: Double): String = String.format(Locale.FRANCE, "%.2f", v)

/** « 2,50 » ou « 2.50 » → 2.5 ; vide → 0 */
fun lirePrix(s: String?): Double? {
    val t = s?.trim()?.replace(',', '.')?.replace(" ", "").orEmpty()
    if (t.isEmpty()) return 0.0
    return t.toDoubleOrNull()?.takeIf { it >= 0 }
}

/** Tri « naturel » : A-2 avant A-10, Rayon 9 avant Rayon 10. */
val ordreNaturel: Comparator<String> = Comparator { a, b ->
    val morceaux = Regex("\\d+|\\D+")
    val x = morceaux.findAll(a.lowercase(Locale.FRANCE)).map { it.value }.toList()
    val y = morceaux.findAll(b.lowercase(Locale.FRANCE)).map { it.value }.toList()
    for (i in 0 until minOf(x.size, y.size)) {
        val nx = x[i].toBigIntegerOrNull()
        val ny = y[i].toBigIntegerOrNull()
        val c = if (nx != null && ny != null) nx.compareTo(ny) else x[i].compareTo(y[i])
        if (c != 0) return@Comparator c
    }
    x.size.compareTo(y.size).takeIf { it != 0 } ?: a.compareTo(b)
}

/** Résumé « 1 gros carton + 2 cartons + 5 pièces = 285 pièces » pour un groupe de saisies. */
fun resumePieces(liste: List<Entree>): String {
    val palettes = liste.filter { it.estPalette }.sumOf { it.quantite }
    val gros = liste.filter { it.estGros }.sumOf { it.quantite }
    val cartons = liste.filter { it.estCarton }.sumOf { it.quantite }
    val vrac = liste.filter { it.estPiece }.sumOf { it.quantite }
    val total = liste.sumOf { it.pieces() }
    val morceaux = listOfNotNull(
        if (palettes > 0) "$palettes palette(s)" else null,
        if (gros > 0) "$gros gros carton(s)" else null,
        if (cartons > 0) "$cartons carton(s)" else null,
        if (vrac > 0) "$vrac pièce(s)" else null
    )
    return if (palettes == 0 && gros == 0 && cartons == 0) "$total pièce(s)" else morceaux.joinToString(" + ") + " = $total pièces"
}

/**
 * Stockage de l'inventaire en cours dans un CSV (séparateur ';' pour Excel en français).
 * Fichier : <stockage interne de l'appli>/inventaire.csv
 * Toutes les méthodes sont synchronisées : l'envoi vers le Raspberry tourne sur un autre fil.
 */
class InventaireStore(private val dossier: File) {

    private val fichier = File(dossier, "inventaire.csv")
    private val fichierSuppressions = File(dossier, "suppressions.txt")
    /**
     * Fiches articles, gardées d'un inventaire à l'autre :
     * référence ; pièces par carton ; cartons par gros carton ; catégorie ; prix par pièce
     * (fichier historique « conditionnements.csv », complété de nouvelles colonnes).
     */
    private val fichierFiches = File(dossier, "conditionnements.csv")
    /** Catégories créées (même si aucun article n'y est encore rangé). */
    private val fichierCategories = File(dossier, "categories.txt")

    @Synchronized
    fun fiches(): MutableMap<String, Fiche> {
        if (!fichierFiches.exists()) return mutableMapOf()
        return fichierFiches.readLines(Charsets.UTF_8)
            .mapNotNull { l ->
                decouper(l).takeIf { it.size >= 2 && it[0].isNotBlank() }?.let { c ->
                    c[0] to Fiche(
                        parCarton = c[1].trim().toIntOrNull() ?: 0,
                        cartonsParGros = c.getOrNull(2)?.trim()?.toIntOrNull() ?: 0,
                        categorie = c.getOrNull(3)?.trim().orEmpty(),
                        prix = c.getOrNull(4)?.trim()?.toDoubleOrNull() ?: 0.0,
                        nom = c.getOrNull(5)?.trim().orEmpty(),
                        emplacement = c.getOrNull(6)?.trim().orEmpty(),
                        codeBarre = c.getOrNull(7)?.trim().orEmpty(),
                        parPalette = c.getOrNull(8)?.trim()?.toIntOrNull() ?: 0
                    )
                }
            }
            .toMap().toMutableMap()
    }

    fun fiche(reference: String): Fiche? = fiches()[reference]
    fun parCarton(reference: String): Int? = fiche(reference)?.parCarton?.takeIf { it > 0 }
    fun cartonsParGros(reference: String): Int? = fiche(reference)?.cartonsParGros?.takeIf { it > 0 }
    fun parPalette(reference: String): Int? = fiche(reference)?.parPalette?.takeIf { it > 0 }

    @Synchronized
    private fun ecrireFiches(m: Map<String, Fiche>) {
        fichierFiches.writeText(
            m.entries.joinToString("") { (ref, f) ->
                listOf(
                    ref, f.parCarton.toString(), f.cartonsParGros.toString(), f.categorie, f.prix.toString(),
                    f.nom, f.emplacement, f.codeBarre, f.parPalette.toString()
                )
                    .joinToString(";") { champ(it) } + "\n"
            },
            Charsets.UTF_8
        )
    }

    /** Retient le conditionnement d'une référence ; null = ne pas changer cette valeur. */
    @Synchronized
    fun memoriserConditionnement(reference: String, parCarton: Int?, cartonsParGros: Int?, parPalette: Int? = null) {
        val m = fiches()
        val ancien = m[reference] ?: Fiche()
        val nouveau = ancien.copy(
            parCarton = parCarton ?: ancien.parCarton,
            cartonsParGros = cartonsParGros ?: ancien.cartonsParGros,
            parPalette = parPalette ?: ancien.parPalette
        )
        if (m[reference] == nouveau) return
        m[reference] = nouveau
        ecrireFiches(m)
    }

    /**
     * Retient la catégorie et le prix d'un article, et les reporte sur toutes ses saisies
     * de l'inventaire en cours (elles seront renvoyées au Raspberry).
     */
    @Synchronized
    fun memoriserFiche(reference: String, categorie: String, prix: Double) {
        val m = fiches()
        val ancien = m[reference] ?: Fiche()
        val nouveau = ancien.copy(categorie = categorie, prix = prix)
        if (m[reference] != nouveau) {
            m[reference] = nouveau
            ecrireFiches(m)
        }
        if (categorie.isNotEmpty()) ajouterCategorie(categorie)
        val liste = lire()
        if (liste.any { it.reference == reference && (it.categorie != categorie || it.prix != prix) })
            ecrireTout(liste.map {
                if (it.reference == reference) it.copy(categorie = categorie, prix = prix, envoye = false) else it
            })
    }

    /**
     * Fiches reçues du serveur : elles remplacent celles du téléphone, et la catégorie / le prix
     * sont reportés sur les saisies de l'inventaire en cours.
     */
    @Synchronized
    fun appliquerFichesServeur(recues: Map<String, Fiche>) {
        val m = fiches()
        m.putAll(recues)
        ecrireFiches(m)
        recues.values.map { it.categorie }.filter { it.isNotEmpty() }.distinct().forEach { ajouterCategorie(it) }
        val liste = lire()
        if (liste.any { e -> recues[e.reference]?.let { it.categorie != e.categorie || it.prix != e.prix } == true })
            ecrireTout(liste.map { e ->
                val f = recues[e.reference]
                if (f != null && (f.categorie != e.categorie || f.prix != e.prix))
                    e.copy(categorie = f.categorie, prix = f.prix, envoye = false)
                else e
            })
    }

    /**
     * Liste des catégories gérée sur le serveur : elle remplace celle du téléphone
     * (on garde celles déjà utilisées dans l'inventaire en cours, le temps qu'elles arrivent au serveur).
     */
    @Synchronized
    fun synchroniserCategories(serveur: List<String>) {
        val utilisees = lire().map { it.categorie }
        val liste = (serveur + utilisees).map { it.trim() }.filter { it.isNotEmpty() }.distinct()
        fichierCategories.writeText(liste.joinToString("") { it + "\n" }, Charsets.UTF_8)
    }

    // ---------- Emplacements préparés à l'avance ----------

    private val fichierEmplacements = File(dossier, "emplacements.txt")
    // Changements faits sur le téléphone, à envoyer au serveur (qui tient la liste de référence)
    private val fichierEmplAjouts = File(dossier, "emplacements_ajouts.txt")
    private val fichierEmplSuppressions = File(dossier, "emplacements_suppressions.txt")
    private val reperePremierEnvoi = File(dossier, "emplacements_synchro.ok")
    // Site de chaque emplacement (« nom<TAB>magasin|depot »), tenu par le serveur ; ajouts du téléphone en attente compris
    private val fichierSites = File(dossier, "emplacements_sites.txt")

    private var cacheSites: Map<String, String>? = null

    @Synchronized
    fun sites(): Map<String, String> = cacheSites ?: lireLignes(fichierSites).mapNotNull { l ->
        val p = l.split('\t'); if (p.size == 2 && p[0].isNotBlank()) p[0] to p[1] else null }.toMap()
        .also { cacheSites = it }

    @Synchronized
    private fun ecrireSites(m: Map<String, String>) {
        fichierSites.writeText(m.entries.joinToString("") { "${it.key}\t${it.value}\n" }, Charsets.UTF_8)
        cacheSites = m
    }

    /** Site d'un emplacement (magasin / depot), ou null s'il n'est pas encore connu. */
    fun siteDe(nom: String): String? {
        val m = sites()
        return m[nom] ?: m.entries.firstOrNull { it.key.equals(nom, ignoreCase = true) }?.value
    }

    @Synchronized
    fun definirSite(nom: String, site: String) = ecrireSites(sites() + (nom to site))

    /** Sites reçus du serveur (ceux des emplacements ajoutés ici et pas encore envoyés sont gardés). */
    @Synchronized
    fun appliquerSitesServeur(serveur: Map<String, String>) {
        val local = sites()
        val enAttente = lireLignes(fichierEmplAjouts).mapNotNull { n -> local[n]?.let { n to it } }.toMap()
        ecrireSites(serveur + enAttente)
    }

    private fun lireLignes(f: File) = if (f.exists()) f.readLines(Charsets.UTF_8).filter { it.isNotBlank() } else emptyList()
    private fun ecrireLignes(f: File, l: List<String>) = f.writeText(l.distinct().joinToString("") { it + "\n" }, Charsets.UTF_8)

    private fun noterAjout(nom: String) {
        ecrireLignes(fichierEmplAjouts, lireLignes(fichierEmplAjouts) + nom)
        ecrireLignes(fichierEmplSuppressions, lireLignes(fichierEmplSuppressions) - nom)
    }

    private fun noterSuppression(nom: String) {
        ecrireLignes(fichierEmplSuppressions, lireLignes(fichierEmplSuppressions) + nom)
        ecrireLignes(fichierEmplAjouts, lireLignes(fichierEmplAjouts) - nom)
    }

    /** (ajouts, suppressions) à envoyer ; la première fois, toute la liste du téléphone est envoyée. */
    @Synchronized
    fun emplacementsAEnvoyer(): Pair<List<String>, List<String>> {
        val ajouts = if (reperePremierEnvoi.exists()) lireLignes(fichierEmplAjouts)
        else (emplacements() + lireLignes(fichierEmplAjouts)).distinct()
        return Pair(ajouts, lireLignes(fichierEmplSuppressions))
    }

    @Synchronized
    fun emplacementsEnvoyes(ajouts: List<String>, suppressions: List<String>) {
        ecrireLignes(fichierEmplAjouts, lireLignes(fichierEmplAjouts) - ajouts.toSet())
        ecrireLignes(fichierEmplSuppressions, lireLignes(fichierEmplSuppressions) - suppressions.toSet())
        reperePremierEnvoi.createNewFile()
    }

    /** Liste reçue du serveur : elle devient celle du téléphone (en gardant les changements pas encore envoyés). */
    @Synchronized
    fun appliquerEmplacementsServeur(serveur: List<String>) {
        if (!reperePremierEnvoi.exists()) return // la liste du téléphone n'a pas encore été envoyée
        val supprimes = lireLignes(fichierEmplSuppressions).toSet()
        ecrireEmplacements((serveur + lireLignes(fichierEmplAjouts)).filter { it !in supprimes })
    }

    /** Renommages faits sur le serveur : reportés sur les saisies de l'inventaire en cours. */
    @Synchronized
    fun appliquerRenommagesEmplacements(renommages: List<Pair<String, String>>) {
        if (renommages.isEmpty()) return
        var liste = lire()
        var change = false
        for ((ancien, nouveau) in renommages) {
            if (liste.any { it.emplacement == ancien }) {
                liste = liste.map { if (it.emplacement == ancien) it.copy(emplacement = nouveau, envoye = false) else it }.toMutableList()
                change = true
            }
        }
        if (change) ecrireTout(liste)
    }

    @Synchronized
    fun emplacements(): List<String> =
        (if (fichierEmplacements.exists()) fichierEmplacements.readLines(Charsets.UTF_8) else emptyList())
            .map { it.trim() }.filter { it.isNotEmpty() }.distinct().sortedWith(ordreNaturel)

    @Synchronized
    private fun ecrireEmplacements(liste: List<String>) {
        fichierEmplacements.writeText(
            liste.map { it.trim() }.filter { it.isNotEmpty() }.distinct().sortedWith(ordreNaturel)
                .joinToString("") { it + "\n" },
            Charsets.UTF_8
        )
    }

    /** Ajoute des emplacements ; retourne le nombre réellement ajoutés (les doublons sont ignorés). */
    @Synchronized
    fun ajouterEmplacements(noms: List<String>, site: String? = null): Int {
        val existants = emplacements()
        val cles = existants.map { it.uppercase(Locale.FRANCE) }.toMutableSet()
        val nouveaux = noms.map { it.trim() }.filter { it.isNotEmpty() && cles.add(it.uppercase(Locale.FRANCE)) }
        if (nouveaux.isNotEmpty()) ecrireEmplacements(existants + nouveaux)
        if (site != null && nouveaux.isNotEmpty()) ecrireSites(sites() + nouveaux.map { it to site })
        nouveaux.forEach { noterAjout(it) }
        return nouveaux.size
    }

    /** Renomme un emplacement dans la liste et dans les saisies de l'inventaire en cours. */
    @Synchronized
    fun renommerEmplacement(ancien: String, nouveau: String) {
        ecrireEmplacements(emplacements().map { if (it == ancien) nouveau.trim() else it })
        siteDe(ancien)?.let { definirSite(nouveau.trim(), it) }
        noterSuppression(ancien)
        noterAjout(nouveau.trim())
        val liste = lire()
        if (liste.any { it.emplacement == ancien })
            ecrireTout(liste.map { if (it.emplacement == ancien) it.copy(emplacement = nouveau.trim(), envoye = false) else it })
    }

    /** Retire un emplacement de la liste (les saisies déjà faites le gardent). */
    @Synchronized
    fun supprimerEmplacement(nom: String) {
        ecrireEmplacements(emplacements().filter { it != nom })
        noterSuppression(nom)
    }

    /** Articles supprimés sur le serveur : retirés des fiches (les saisies déjà faites restent). */
    @Synchronized
    fun supprimerFiches(refs: List<String>) {
        if (refs.isEmpty()) return
        val m = fiches()
        if (refs.any { m.remove(it) != null }) ecrireFiches(m)
    }

    /** Référence de l'article qui porte ce code-barres (null si aucun). */
    fun referenceParCode(code: String): String? {
        val c = code.trim()
        if (c.isEmpty()) return null
        return fiches().entries.firstOrNull { it.value.codeBarre.equals(c, ignoreCase = true) }?.key
    }

    /** Nom (désignation) d'un article s'il est connu. */
    fun nom(reference: String): String = fiche(reference)?.nom.orEmpty()

    /** Toutes les catégories : créées à la main + celles des fiches, triées. */
    @Synchronized
    fun categories(): List<String> {
        val creees = if (fichierCategories.exists()) fichierCategories.readLines(Charsets.UTF_8) else emptyList()
        return (creees + fiches().values.map { it.categorie })
            .map { it.trim() }.filter { it.isNotEmpty() }
            .distinct().sortedBy { it.lowercase(Locale.FRANCE) }
    }

    @Synchronized
    fun ajouterCategorie(nom: String) {
        val n = nom.trim()
        if (n.isEmpty()) return
        val creees = if (fichierCategories.exists()) fichierCategories.readLines(Charsets.UTF_8) else emptyList()
        if (n in creees) return
        fichierCategories.writeText((creees + n).joinToString("") { it + "\n" }, Charsets.UTF_8)
    }

    /** Renomme une catégorie partout (liste, fiches, saisies en cours). Nouveau nom vide = supprimer. */
    @Synchronized
    fun renommerCategorie(ancien: String, nouveau: String) {
        val n = nouveau.trim()
        val creees = (if (fichierCategories.exists()) fichierCategories.readLines(Charsets.UTF_8) else emptyList())
            .map { if (it == ancien) n else it }.filter { it.isNotBlank() }.distinct()
        fichierCategories.writeText(creees.joinToString("") { it + "\n" }, Charsets.UTF_8)
        ecrireFiches(fiches().mapValues { (_, f) -> if (f.categorie == ancien) f.copy(categorie = n) else f })
        val liste = lire()
        if (liste.any { it.categorie == ancien })
            ecrireTout(liste.map { if (it.categorie == ancien) it.copy(categorie = n, envoye = false) else it })
    }

    /** Nombre d'articles (fiches) rangés dans chaque catégorie. */
    @Synchronized
    fun articlesParCategorie(): Map<String, Int> =
        fiches().values.filter { it.categorie.isNotEmpty() }.groupingBy { it.categorie }.eachCount()

    /** Articles connus (fiches) de la catégorie qui n'ont encore aucune saisie dans l'inventaire en cours. */
    @Synchronized
    fun nonComptes(categorie: String?): List<String> {
        val comptees = lire().map { it.reference }.toSet()
        return fiches().filter { (ref, f) -> ref !in comptees && (categorie == null || f.categorie == categorie) }
            .keys.sortedBy { it.lowercase(Locale.FRANCE) }
    }
    val dossierPhotos = File(dossier, "photos").apply { mkdirs() }
    /** Photo prise avant de valider la saisie en cours. */
    val photoEnAttente = File(dossierPhotos, "attente.jpg")

    fun photo(id: String) = File(dossierPhotos, "$id.jpg")
    fun aPhoto(id: String) = photo(id).exists()
    private fun repereEnvoi(id: String) = File(dossierPhotos, "$id.ok")

    /** Rattache la photo en attente à une saisie qui vient d'être validée. */
    @Synchronized
    fun attacherPhotoEnAttente(id: String) {
        if (photoEnAttente.exists()) {
            photo(id).delete()
            photoEnAttente.renameTo(photo(id))
            repereEnvoi(id).delete()
        }
    }

    /** A appeler quand la photo d'une saisie vient d'être prise ou remplacée. */
    @Synchronized
    fun photoModifiee(id: String) { repereEnvoi(id).delete() }

    @Synchronized
    fun photosAEnvoyer(): List<String> =
        (dossierPhotos.listFiles() ?: emptyArray())
            .filter { it.extension == "jpg" && it.name != photoEnAttente.name }
            .map { it.nameWithoutExtension }
            .filter { !repereEnvoi(it).exists() }

    @Synchronized
    fun marquerPhotoEnvoyee(id: String) { repereEnvoi(id).createNewFile() }

    // ---- demandes de recomptage reçues du serveur (stock négatif, ou demandées depuis le serveur)
    private val fichierRecomptages = File(dossier, "recomptages.csv")
    private val fichierRecomptagesFaits = File(dossier, "recomptages_faits.txt")

    /** Remplace la liste par celle du serveur (demandes encore ouvertes). */
    @Synchronized
    fun enregistrerRecomptages(liste: List<Recomptage>) {
        fichierRecomptages.writeText(liste.joinToString("") {
            listOf(it.id.toString(), it.reference, it.emplacement, it.demande, it.motif, it.site).joinToString(";") { c -> champ(c) } + "\n"
        }, Charsets.UTF_8)
        // un recomptage fait ici ne reste « fait » que tant que le serveur ne l'a pas encore clôturé
        val ouverts = liste.map { it.id.toString() }.toSet()
        ecrireLignes(fichierRecomptagesFaits, lireLignes(fichierRecomptagesFaits).filter { it in ouverts })
    }

    /** Demandes encore à faire sur ce téléphone. */
    @Synchronized
    fun recomptagesAFaire(): List<Recomptage> {
        val faits = lireLignes(fichierRecomptagesFaits).toSet()
        return lireLignes(fichierRecomptages).mapNotNull { l ->
            val c = decouper(l)
            val id = c.getOrNull(0)?.toIntOrNull() ?: return@mapNotNull null
            Recomptage(id, c.getOrNull(1).orEmpty(), c.getOrNull(2).orEmpty(), c.getOrNull(3).orEmpty(), c.getOrNull(4).orEmpty(),
                c.getOrNull(5).orEmpty())
        }.filter { it.id.toString() !in faits }
    }

    @Synchronized
    fun marquerRecomptageFait(id: Int) {
        ecrireLignes(fichierRecomptagesFaits, lireLignes(fichierRecomptagesFaits) + id.toString())
    }
    private val entete =
        "date;reference;quantite;source;id;envoye;emplacement;unite;par_carton;sous_pieces;cartons_par_gros;categorie;prix;recomptage;par_palette"

    @Synchronized
    fun lire(): MutableList<Entree> {
        if (!fichier.exists()) return mutableListOf()
        var anciennesLignes = false
        val liste = fichier.readLines(Charsets.UTF_8)
            .drop(1)
            .filter { it.isNotBlank() }
            .mapNotNull { l -> analyser(l)?.also { if (it.second) anciennesLignes = true }?.first }
            .toMutableList()
        if (anciennesLignes) ecrireTout(liste) // fige les identifiants des lignes de l'ancien format
        return liste
    }

    @Synchronized
    fun ajouter(e: Entree) {
        if (!fichier.exists()) fichier.writeText(entete + "\n", Charsets.UTF_8)
        fichier.appendText(versLigne(e) + "\n", Charsets.UTF_8)
    }

    @Synchronized
    fun supprimer(id: String) {
        val tout = lire()
        // saisie de recomptage effacée : la demande redevient à faire (le serveur la rouvre aussi)
        tout.firstOrNull { it.id == id && it.recomptage > 0 }?.let { e ->
            ecrireLignes(fichierRecomptagesFaits, lireLignes(fichierRecomptagesFaits).filter { it != e.recomptage.toString() })
        }
        ecrireTout(tout.filter { it.id != id })
        photo(id).delete(); repereEnvoi(id).delete()
        fichierSuppressions.appendText(id + "\n", Charsets.UTF_8) // à supprimer aussi sur le Raspberry
    }

    /** Corrige une saisie ; elle sera renvoyée au Raspberry avec les nouvelles valeurs. */
    @Synchronized
    fun modifier(e: Entree) {
        ecrireTout(lire().map { if (it.id == e.id) e.copy(envoye = false) else it })
    }

    @Synchronized
    fun marquerEnvoyes(ids: Set<String>) {
        ecrireTout(lire().map { if (it.id in ids) it.copy(envoye = true) else it })
    }

    @Synchronized
    fun suppressionsEnAttente(): List<String> =
        if (fichierSuppressions.exists()) fichierSuppressions.readLines().filter { it.isNotBlank() } else emptyList()

    @Synchronized
    fun retirerSuppression(id: String) {
        val reste = suppressionsEnAttente().filter { it != id }
        fichierSuppressions.writeText(reste.joinToString("") { it + "\n" }, Charsets.UTF_8)
    }

    @Synchronized
    private fun ecrireTout(liste: List<Entree>) {
        val contenu = StringBuilder(entete).append('\n')
        liste.forEach { contenu.append(versLigne(it)).append('\n') }
        fichier.writeText(contenu.toString(), Charsets.UTF_8)
    }

    /** Retire de la liste les saisies envoyées que le serveur n'a plus (nouvel inventaire) ; gardées dans archives/. */
    @Synchronized
    fun archiverAbsentes(surServeur: Set<String>): Int {
        val tout = lire()
        val (parties, gardees) = tout.partition { it.envoye && it.id !in surServeur }
        if (parties.isEmpty()) return 0
        val h = horodatage()
        val dest = File(dossier, "archives/inventaire_${h}_serveur.csv")
        dest.parentFile?.mkdirs()
        dest.writeText(entete + "\n" + parties.joinToString("") { versLigne(it) + "\n" }, Charsets.UTF_8)
        val photosArchive = File(dossier, "archives/photos_${h}_serveur")
        parties.forEach { e ->
            val p = photo(e.id)
            if (p.exists()) { photosArchive.mkdirs(); p.renameTo(File(photosArchive, p.name)) }
            repereEnvoi(e.id).delete()
        }
        ecrireTout(gardees)
        return parties.size
    }

    /** Met l'inventaire en cours de côté (dossier archives/) et repart à zéro. */
    @Synchronized
    fun archiver() {
        if (!fichier.exists()) return
        val dest = File(dossier, "archives/inventaire_${horodatage()}.csv")
        dest.parentFile?.mkdirs()
        fichier.copyTo(dest, overwrite = true)
        fichier.delete()
        // les photos partent dans les archives avec l'inventaire
        val photosArchive = File(dossier, "archives/photos_${horodatage()}")
        if ((dossierPhotos.listFiles() ?: emptyArray()).isNotEmpty()) {
            photosArchive.parentFile?.mkdirs()
            dossierPhotos.renameTo(photosArchive)
            dossierPhotos.mkdirs()
        }
    }

    /**
     * Fichiers à partager : totaux par référence, par catégorie, par emplacement, détail, et zip des photos.
     * categorie = null : tout l'inventaire ; sinon seulement cette catégorie ("" = sans catégorie).
     */
    @Synchronized
    fun exporter(categorie: String? = null): List<File> {
        val liste = lire().filter { categorie == null || it.categorie == categorie }
        val dossierExport = File(dossier, "export").apply { mkdirs() }
        dossierExport.listFiles()?.forEach { it.delete() }
        val suffixe = if (categorie == null) "" else "_" + categorie.ifEmpty { "sans_categorie" }
            .replace(Regex("[^A-Za-z0-9À-ÿ._-]"), "_").take(30)
        val h = horodatage() + suffixe
        val bom = "﻿" // pour qu'Excel affiche bien les accents

        val detail = File(dossierExport, "inventaire_detail_$h.csv")
        detail.writeText(
            bom + "date;emplacement;categorie;reference;unite;quantite;colis_par_palette;cartons_par_gros;pieces_par_carton;total_pieces;" +
                "sous_pieces;prix_unitaire;valeur;source;photo\n" +
                liste.joinToString("") {
                    listOf(
                        it.date, it.emplacement, it.categorie, it.reference,
                        when { it.estPalette -> "palette"; it.estGros -> "gros carton"; it.estCarton -> "carton"; else -> "pièce" },
                        it.quantite.toString(),
                        if (it.estPalette) it.parPalette.toString() else "",
                        if (it.estGros || (it.estPalette && it.cartonsParGros > 0)) it.cartonsParGros.toString() else "",
                        if (it.estPiece) "" else it.parCarton.toString(),
                        it.pieces().toString(), it.sousPieces?.toString() ?: "",
                        if (it.prix > 0) nombreCsv(it.prix) else "", if (it.prix > 0) nombreCsv(it.valeur()) else "",
                        it.source,
                        if (aPhoto(it.id)) nomPhoto(it) else ""
                    )
                        .joinToString(";") { c -> champ(c) } + "\n"
                },
            Charsets.UTF_8
        )

        val totaux = File(dossierExport, "inventaire_totaux_$h.csv")
        val lignes = liste.groupBy { it.reference }
            .toSortedMap()
            .map { (ref, s) ->
                val prix = s.last().prix
                "${champ(ref)};${champ(s.last().categorie)};${colonnesQuantite(s)};" +
                    "${if (prix > 0) nombreCsv(prix) else ""};${nombreCsv(s.sumOf { it.valeur() })};${s.size}"
            }
        totaux.writeText(
            bom + "reference;categorie;palettes;gros_cartons;cartons;pieces_vrac;total_pieces;prix_unitaire;valeur;nb_saisies\n" +
                lignes.joinToString("") { it + "\n" } +
                ";TOTAL;;;;${liste.sumOf { it.pieces() }};;${nombreCsv(liste.sumOf { it.valeur() })};${liste.size}\n",
            Charsets.UTF_8
        )

        val parCategorie = File(dossierExport, "inventaire_categories_$h.csv")
        val lignesCat = liste.groupBy { it.categorie }
            .toSortedMap(compareBy<String>({ it.lowercase(Locale.FRANCE) }, { it }))
            .map { (cat, s) ->
                "${champ(cat.ifEmpty { "(sans catégorie)" })};${s.map { it.reference }.distinct().size};" +
                    "${s.sumOf { it.pieces() }};${nombreCsv(s.sumOf { it.valeur() })};${s.count { it.prix <= 0 }}"
            }
        parCategorie.writeText(
            bom + "categorie;nb_references;total_pieces;valeur;saisies_sans_prix\n" + lignesCat.joinToString("") { it + "\n" } +
                "TOTAL;${liste.map { it.reference }.distinct().size};${liste.sumOf { it.pieces() }};" +
                "${nombreCsv(liste.sumOf { it.valeur() })};${liste.count { it.prix <= 0 }}\n",
            Charsets.UTF_8
        )

        val parEmplacement = File(dossierExport, "inventaire_emplacements_$h.csv")
        val lignesEmpl = liste.groupBy { Pair(it.emplacement, it.reference) }
            .toList()
            .sortedWith(compareBy({ it.first.first }, { it.first.second }))
            .map { (cle, s) -> "${champ(cle.first)};${champ(cle.second)};${colonnesQuantite(s)};${nombreCsv(s.sumOf { it.valeur() })}" }
        parEmplacement.writeText(
            bom + "emplacement;reference;palettes;gros_cartons;cartons;pieces_vrac;total_pieces;valeur\n" + lignesEmpl.joinToString("") { it + "\n" },
            Charsets.UTF_8
        )

        val fichiers = mutableListOf(totaux, parCategorie, parEmplacement, detail)
        val avecPhoto = liste.filter { aPhoto(it.id) }
        if (avecPhoto.isEmpty()) return fichiers
        val zip = File(dossierExport, "inventaire_photos_$h.zip")
        ZipOutputStream(FileOutputStream(zip)).use { z ->
            avecPhoto.forEach { e ->
                z.putNextEntry(ZipEntry(nomPhoto(e)))
                photo(e.id).inputStream().use { it.copyTo(z) }
                z.closeEntry()
            }
        }
        fichiers.add(zip)
        return fichiers
    }

    private fun colonnesQuantite(s: List<Entree>) =
        "${s.filter { it.estPalette }.sumOf { it.quantite }};" +
        "${s.filter { it.estGros }.sumOf { it.quantite }};${s.filter { it.estCarton }.sumOf { it.quantite }};" +
            "${s.filter { it.estPiece }.sumOf { it.quantite }};${s.sumOf { it.pieces() }}"

    /** Nom lisible de la photo dans les exports : REFERENCE_xxxxxxxx.jpg */
    fun nomPhoto(e: Entree): String {
        val ref = e.reference.replace(Regex("[^A-Za-z0-9._-]"), "_").take(40)
        return "${ref}_${e.id.take(8)}.jpg"
    }

    private fun versLigne(e: Entree) =
        listOf(
            e.date, e.reference, e.quantite.toString(), e.source, e.id, if (e.envoye) "1" else "0", e.emplacement,
            e.unite, e.parCarton.toString(), e.sousPieces?.toString() ?: "", e.cartonsParGros.toString(),
            e.categorie, e.prix.toString(), e.recomptage.toString(), e.parPalette.toString()
        )
            .joinToString(";") { champ(it) }

    private fun champ(s: String): String {
        val propre = s.replace('\n', ' ').replace('\r', ' ')
        return if (propre.contains(';') || propre.contains('"'))
            "\"" + propre.replace("\"", "\"\"") + "\"" else propre
    }

    /** Retourne l'entrée et un indicateur "ligne de l'ancien format (sans id)". */
    private fun analyser(ligne: String): Pair<Entree, Boolean>? {
        val c = decouper(ligne)
        if (c.size < 4) return null
        val q = c[2].trim().toIntOrNull() ?: return null
        val id = c.getOrNull(4)?.trim().orEmpty()
        val envoye = c.getOrNull(5)?.trim() == "1"
        val emplacement = c.getOrNull(6).orEmpty()
        val unite = Entree.uniteValide(c.getOrNull(7)?.trim())
        val parCarton = c.getOrNull(8)?.trim()?.toIntOrNull() ?: 0
        val sousPieces = c.getOrNull(9)?.trim()?.toIntOrNull()
        val parGros = c.getOrNull(10)?.trim()?.toIntOrNull() ?: 0
        val categorie = c.getOrNull(11)?.trim().orEmpty()
        val prix = c.getOrNull(12)?.trim()?.toDoubleOrNull() ?: 0.0
        val recomptage = c.getOrNull(13)?.trim()?.toIntOrNull() ?: 0
        val parPalette = c.getOrNull(14)?.trim()?.toIntOrNull() ?: 0
        return if (id.isEmpty())
            Pair(Entree(c[0], c[1], q, c[3], emplacement = emplacement, unite = unite, parCarton = parCarton,
                sousPieces = sousPieces, cartonsParGros = parGros, categorie = categorie, prix = prix), true)
        else Pair(Entree(c[0], c[1], q, c[3], id, envoye, emplacement, unite, parCarton, sousPieces, parGros, categorie,
            prix, recomptage, parPalette), false)
    }

    private fun decouper(l: String): List<String> {
        val res = mutableListOf<String>()
        val sb = StringBuilder()
        var guillemets = false
        var i = 0
        while (i < l.length) {
            val ch = l[i]
            if (guillemets) {
                if (ch == '"') {
                    if (i + 1 < l.length && l[i + 1] == '"') { sb.append('"'); i++ } else guillemets = false
                } else sb.append(ch)
            } else when (ch) {
                '"' -> guillemets = true
                ';' -> { res.add(sb.toString()); sb.clear() }
                else -> sb.append(ch)
            }
            i++
        }
        res.add(sb.toString())
        return res
    }

    companion object {
        fun horodatage(): String = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.ROOT).format(Date())
        fun maintenant(): String = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.ROOT).format(Date())
    }
}

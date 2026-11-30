package be.on4xav.inventaire

import java.io.File
import java.io.FileOutputStream
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID

data class Entree(
    val date: String,
    val reference: String,
    val quantite: Int,
    val source: String,                       // "code", "texte" ou "manuel"
    val id: String = UUID.randomUUID().toString(),
    val envoye: Boolean = false,              // déjà reçu par le Raspberry ?
    val emplacement: String = "",             // rayon, étagère… (vide = non précisé)
    val unite: String = PIECE,                // "gros", "carton" ou "piece"
    val parCarton: Int = 0,                   // pièces par carton (modes gros et carton)
    val sousPieces: Int? = null,              // mode pièce : sous-pièces restantes (facultatif)
    val cartonsParGros: Int = 0               // cartons par gros carton (mode gros)
) {
    val estGros get() = unite == GROS
    val estCarton get() = unite == CARTON
    val estPiece get() = !estGros && !estCarton

    /** Quantité convertie en pièces. */
    fun pieces(): Int = when {
        estGros -> quantite * cartonsParGros * parCarton
        estCarton -> quantite * parCarton
        else -> quantite
    }

    /** Texte court : « 2 gros cartons (480 pcs) », « 3 cartons (60 pcs) », « 7 pcs + 4 s-p ». */
    fun libelleQuantite(): String {
        val s = if (quantite > 1) "s" else ""
        return when {
            estGros -> "$quantite gros carton$s (${pieces()} pcs)"
            estCarton -> "$quantite carton$s (${pieces()} pcs)"
            else -> "$quantite pc$s" + (sousPieces?.let { " + $it s-p" } ?: "")
        }
    }

    companion object {
        const val GROS = "gros"
        const val CARTON = "carton"
        const val PIECE = "piece"
        fun uniteValide(u: String?) = when (u) { GROS -> GROS; CARTON -> CARTON; else -> PIECE }
    }
}

/** Résumé « 1 gros carton + 2 cartons + 5 pièces = 285 pièces » pour un groupe de saisies. */
fun resumePieces(liste: List<Entree>): String {
    val gros = liste.filter { it.estGros }.sumOf { it.quantite }
    val cartons = liste.filter { it.estCarton }.sumOf { it.quantite }
    val vrac = liste.filter { it.estPiece }.sumOf { it.quantite }
    val total = liste.sumOf { it.pieces() }
    val morceaux = listOfNotNull(
        if (gros > 0) "$gros gros carton(s)" else null,
        if (cartons > 0) "$cartons carton(s)" else null,
        if (vrac > 0) "$vrac pièce(s)" else null
    )
    return if (gros == 0 && cartons == 0) "$total pièce(s)" else morceaux.joinToString(" + ") + " = $total pièces"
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
     * Conditionnement mémorisé par référence (gardé d'un inventaire à l'autre) :
     * référence → (pièces par carton, cartons par gros carton) ; 0 = pas encore connu.
     */
    private val fichierConditionnements = File(dossier, "conditionnements.csv")

    @Synchronized
    fun conditionnements(): MutableMap<String, Pair<Int, Int>> {
        if (!fichierConditionnements.exists()) return mutableMapOf()
        return fichierConditionnements.readLines(Charsets.UTF_8)
            .mapNotNull { l ->
                decouper(l).takeIf { it.size >= 2 && it[0].isNotBlank() }?.let { c ->
                    c[0] to Pair(c[1].trim().toIntOrNull() ?: 0, c.getOrNull(2)?.trim()?.toIntOrNull() ?: 0)
                }
            }
            .toMap().toMutableMap()
    }

    fun parCarton(reference: String): Int? = conditionnements()[reference]?.first?.takeIf { it > 0 }
    fun cartonsParGros(reference: String): Int? = conditionnements()[reference]?.second?.takeIf { it > 0 }

    /** Retient le conditionnement d'une référence ; null = ne pas changer cette valeur. */
    @Synchronized
    fun memoriserConditionnement(reference: String, parCarton: Int?, cartonsParGros: Int?) {
        val m = conditionnements()
        val ancien = m[reference] ?: Pair(0, 0)
        val nouveau = Pair(parCarton ?: ancien.first, cartonsParGros ?: ancien.second)
        if (m[reference] == nouveau) return
        m[reference] = nouveau
        fichierConditionnements.writeText(
            m.entries.joinToString("") { "${champ(it.key)};${it.value.first};${it.value.second}\n" }, Charsets.UTF_8
        )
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
    private val entete = "date;reference;quantite;source;id;envoye;emplacement;unite;par_carton;sous_pieces;cartons_par_gros"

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
        ecrireTout(lire().filter { it.id != id })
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

    /** Fichiers à partager : totaux par référence, totaux par emplacement, détail, et zip des photos. */
    @Synchronized
    fun exporter(): List<File> {
        val liste = lire()
        val dossierExport = File(dossier, "export").apply { mkdirs() }
        dossierExport.listFiles()?.forEach { it.delete() }
        val h = horodatage()
        val bom = "﻿" // pour qu'Excel affiche bien les accents

        val detail = File(dossierExport, "inventaire_detail_$h.csv")
        detail.writeText(
            bom + "date;emplacement;reference;unite;quantite;cartons_par_gros;pieces_par_carton;total_pieces;sous_pieces;source;photo\n" +
                liste.joinToString("") {
                    listOf(
                        it.date, it.emplacement, it.reference,
                        when { it.estGros -> "gros carton"; it.estCarton -> "carton"; else -> "pièce" },
                        it.quantite.toString(),
                        if (it.estGros) it.cartonsParGros.toString() else "",
                        if (it.estPiece) "" else it.parCarton.toString(),
                        it.pieces().toString(), it.sousPieces?.toString() ?: "", it.source,
                        if (aPhoto(it.id)) nomPhoto(it) else ""
                    )
                        .joinToString(";") { c -> champ(c) } + "\n"
                },
            Charsets.UTF_8
        )

        val totaux = File(dossierExport, "inventaire_totaux_$h.csv")
        val lignes = liste.groupBy { it.reference }
            .toSortedMap()
            .map { (ref, s) -> "${champ(ref)};${colonnesQuantite(s)};${s.size}" }
        totaux.writeText(
            bom + "reference;gros_cartons;cartons;pieces_vrac;total_pieces;nb_saisies\n" + lignes.joinToString("") { it + "\n" },
            Charsets.UTF_8
        )

        val parEmplacement = File(dossierExport, "inventaire_emplacements_$h.csv")
        val lignesEmpl = liste.groupBy { Pair(it.emplacement, it.reference) }
            .toList()
            .sortedWith(compareBy({ it.first.first }, { it.first.second }))
            .map { (cle, s) -> "${champ(cle.first)};${champ(cle.second)};${colonnesQuantite(s)}" }
        parEmplacement.writeText(
            bom + "emplacement;reference;gros_cartons;cartons;pieces_vrac;total_pieces\n" + lignesEmpl.joinToString("") { it + "\n" },
            Charsets.UTF_8
        )

        val fichiers = mutableListOf(totaux, parEmplacement, detail)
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
            e.unite, e.parCarton.toString(), e.sousPieces?.toString() ?: "", e.cartonsParGros.toString()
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
        return if (id.isEmpty())
            Pair(Entree(c[0], c[1], q, c[3], emplacement = emplacement, unite = unite, parCarton = parCarton,
                sousPieces = sousPieces, cartonsParGros = parGros), true)
        else Pair(Entree(c[0], c[1], q, c[3], id, envoye, emplacement, unite, parCarton, sousPieces, parGros), false)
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

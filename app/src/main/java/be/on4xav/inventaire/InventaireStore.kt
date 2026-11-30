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
    val emplacement: String = ""              // rayon, étagère… (vide = non précisé)
)

/**
 * Stockage de l'inventaire en cours dans un CSV (séparateur ';' pour Excel en français).
 * Fichier : <stockage interne de l'appli>/inventaire.csv
 * Toutes les méthodes sont synchronisées : l'envoi vers le Raspberry tourne sur un autre fil.
 */
class InventaireStore(private val dossier: File) {

    private val fichier = File(dossier, "inventaire.csv")
    private val fichierSuppressions = File(dossier, "suppressions.txt")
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
    private val entete = "date;reference;quantite;source;id;envoye;emplacement"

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
    fun modifier(id: String, reference: String, emplacement: String, quantite: Int) {
        ecrireTout(lire().map {
            if (it.id == id) it.copy(reference = reference, emplacement = emplacement, quantite = quantite, envoye = false)
            else it
        })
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
            bom + "date;reference;emplacement;quantite;source;photo\n" +
                liste.joinToString("") {
                    listOf(it.date, it.reference, it.emplacement, it.quantite.toString(), it.source, if (aPhoto(it.id)) nomPhoto(it) else "")
                        .joinToString(";") { c -> champ(c) } + "\n"
                },
            Charsets.UTF_8
        )

        val totaux = File(dossierExport, "inventaire_totaux_$h.csv")
        val lignes = liste.groupBy { it.reference }
            .toSortedMap()
            .map { (ref, saisies) -> "${champ(ref)};${saisies.sumOf { it.quantite }};${saisies.size}" }
        totaux.writeText(bom + "reference;quantite_totale;nb_saisies\n" + lignes.joinToString("") { it + "\n" }, Charsets.UTF_8)

        val parEmplacement = File(dossierExport, "inventaire_emplacements_$h.csv")
        val lignesEmpl = liste.groupBy { Pair(it.emplacement, it.reference) }
            .toList()
            .sortedWith(compareBy({ it.first.first }, { it.first.second }))
            .map { (cle, saisies) -> "${champ(cle.first)};${champ(cle.second)};${saisies.sumOf { it.quantite }}" }
        parEmplacement.writeText(bom + "emplacement;reference;quantite\n" + lignesEmpl.joinToString("") { it + "\n" }, Charsets.UTF_8)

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

    /** Nom lisible de la photo dans les exports : REFERENCE_xxxxxxxx.jpg */
    fun nomPhoto(e: Entree): String {
        val ref = e.reference.replace(Regex("[^A-Za-z0-9._-]"), "_").take(40)
        return "${ref}_${e.id.take(8)}.jpg"
    }

    private fun versLigne(e: Entree) =
        listOf(e.date, e.reference, e.quantite.toString(), e.source, e.id, if (e.envoye) "1" else "0", e.emplacement)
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
        return if (id.isEmpty()) Pair(Entree(c[0], c[1], q, c[3], emplacement = emplacement), true)
        else Pair(Entree(c[0], c[1], q, c[3], id, envoye, emplacement), false)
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

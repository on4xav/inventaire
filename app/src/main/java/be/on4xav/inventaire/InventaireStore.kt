package be.on4xav.inventaire

import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

data class Entree(
    val date: String,
    val reference: String,
    val quantite: Int,
    val source: String // "code" ou "texte" ou "manuel"
)

/**
 * Stockage de l'inventaire en cours dans un CSV (séparateur ';' pour Excel en français).
 * Fichier : <stockage interne de l'appli>/inventaire.csv
 */
class InventaireStore(private val dossier: File) {

    private val fichier = File(dossier, "inventaire.csv")
    private val entete = "date;reference;quantite;source"

    fun lire(): MutableList<Entree> {
        if (!fichier.exists()) return mutableListOf()
        return fichier.readLines(Charsets.UTF_8)
            .drop(1)
            .filter { it.isNotBlank() }
            .mapNotNull { analyser(it) }
            .toMutableList()
    }

    fun ajouter(e: Entree) {
        if (!fichier.exists()) fichier.writeText(entete + "\n", Charsets.UTF_8)
        fichier.appendText(versLigne(e) + "\n", Charsets.UTF_8)
    }

    fun ecrireTout(liste: List<Entree>) {
        val contenu = StringBuilder(entete).append('\n')
        liste.forEach { contenu.append(versLigne(it)).append('\n') }
        fichier.writeText(contenu.toString(), Charsets.UTF_8)
    }

    /** Met l'inventaire en cours de côté (dossier archives/) et repart à zéro. */
    fun archiver() {
        if (!fichier.exists()) return
        val dest = File(dossier, "archives/inventaire_${horodatage()}.csv")
        dest.parentFile?.mkdirs()
        fichier.copyTo(dest, overwrite = true)
        fichier.delete()
    }

    /** Crée deux fichiers à partager : le détail des saisies et les totaux par référence. */
    fun exporter(): List<File> {
        val liste = lire()
        val dossierExport = File(dossier, "export").apply { mkdirs() }
        dossierExport.listFiles()?.forEach { it.delete() }
        val h = horodatage()
        val bom = "﻿" // pour qu'Excel affiche bien les accents

        val detail = File(dossierExport, "inventaire_detail_$h.csv")
        detail.writeText(bom + entete + "\n" + liste.joinToString("") { versLigne(it) + "\n" }, Charsets.UTF_8)

        val totaux = File(dossierExport, "inventaire_totaux_$h.csv")
        val lignes = liste.groupBy { it.reference }
            .toSortedMap()
            .map { (ref, saisies) -> "${champ(ref)};${saisies.sumOf { it.quantite }};${saisies.size}" }
        totaux.writeText(bom + "reference;quantite_totale;nb_saisies\n" + lignes.joinToString("") { it + "\n" }, Charsets.UTF_8)

        return listOf(totaux, detail)
    }

    private fun versLigne(e: Entree) =
        listOf(e.date, e.reference, e.quantite.toString(), e.source).joinToString(";") { champ(it) }

    private fun champ(s: String): String {
        val propre = s.replace('\n', ' ').replace('\r', ' ')
        return if (propre.contains(';') || propre.contains('"'))
            "\"" + propre.replace("\"", "\"\"") + "\"" else propre
    }

    private fun analyser(ligne: String): Entree? {
        val c = decouper(ligne)
        if (c.size < 4) return null
        val q = c[2].trim().toIntOrNull() ?: return null
        return Entree(c[0], c[1], q, c[3])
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

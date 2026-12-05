package be.on4xav.inventaire

import android.content.Context
import android.graphics.Typeface
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.style.ForegroundColorSpan
import android.text.style.StyleSpan
import android.view.View
import android.view.ViewGroup
import android.widget.ArrayAdapter
import android.widget.Filter
import android.widget.TextView
import java.text.Normalizer
import java.util.Locale

/** Une proposition : la valeur insérée dans le champ (référence ou emplacement) et un texte d'aide (nom). */
data class Suggestion(val valeur: String, val detail: String = "") {
    override fun toString() = valeur // ce que le champ reçoit quand on choisit la proposition
}

/**
 * Propositions pendant la frappe : cherche dans la référence ET dans le nom,
 * sans tenir compte des majuscules, des accents ni des espaces / tirets.
 * Ordre : la référence commence par le texte tapé, puis la contient, puis le nom le contient.
 */
class AdaptateurSuggestions(context: Context) :
    ArrayAdapter<Suggestion>(context, android.R.layout.simple_dropdown_item_1line, mutableListOf()) {

    private var toutes: List<Suggestion> = emptyList()
    /** true = champ vide : proposer toute la liste (emplacements) ; false = rien (articles). */
    @Volatile var toutSiVide = false
    private var resultats: List<Suggestion> = emptyList()

    fun remplacer(liste: List<Suggestion>) {
        toutes = liste.distinctBy { it.valeur }
    }

    override fun getCount() = resultats.size
    override fun getItem(position: Int) = resultats[position]

    override fun getView(position: Int, convertView: View?, parent: ViewGroup): View {
        val v = super.getView(position, convertView, parent) as TextView
        val s = resultats[position]
        val texte = SpannableStringBuilder(s.valeur)
        texte.setSpan(StyleSpan(Typeface.BOLD), 0, s.valeur.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        if (s.detail.isNotEmpty()) {
            val debut = texte.length
            texte.append("   ").append(s.detail)
            texte.setSpan(ForegroundColorSpan(0xFF6B7785.toInt()), debut, texte.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        }
        v.text = texte
        v.textSize = 21f
        v.maxLines = 2
        val d = context.resources.displayMetrics.density
        v.minHeight = (60 * d).toInt()
        v.setPadding((16 * d).toInt(), (10 * d).toInt(), (16 * d).toInt(), (10 * d).toInt())
        return v
    }

    private val filtre = object : Filter() {
        override fun performFiltering(saisie: CharSequence?): FilterResults {
            val cle = normaliser(saisie?.toString().orEmpty())
            val trouves = if (cle.isEmpty()) { if (toutSiVide) toutes.take(MAX_TOUT) else emptyList() } else {
                val debut = mutableListOf<Suggestion>()
                val dansRef = mutableListOf<Suggestion>()
                val dansNom = mutableListOf<Suggestion>()
                for (s in toutes) {
                    val ref = normaliser(s.valeur)
                    when {
                        ref == cle -> debut.add(0, s)
                        ref.startsWith(cle) -> debut.add(s)
                        ref.contains(cle) -> dansRef.add(s)
                        normaliser(s.detail).contains(cle) -> dansNom.add(s)
                    }
                }
                (debut + dansRef + dansNom).take(MAX)
            }
            return FilterResults().apply { values = trouves; count = trouves.size }
        }

        @Suppress("UNCHECKED_CAST")
        override fun publishResults(saisie: CharSequence?, r: FilterResults?) {
            resultats = (r?.values as? List<Suggestion>).orEmpty()
            if (resultats.isEmpty()) notifyDataSetInvalidated() else notifyDataSetChanged()
        }

        override fun convertResultToString(resultat: Any?) = (resultat as? Suggestion)?.valeur ?: ""
    }

    override fun getFilter(): Filter = filtre

    companion object {
        private const val MAX = 30
        private const val MAX_TOUT = 300

        /** « S417-Rose » → « s417rose » ; « Sacré Cœur » → « sacrecoeur » */
        fun normaliser(s: String): String =
            Normalizer.normalize(s.lowercase(Locale.FRANCE).replace("œ", "oe").replace("æ", "ae"), Normalizer.Form.NFD)
                .replace(Regex("\\p{M}+"), "")
                .replace(Regex("[^a-z0-9]"), "")
    }
}

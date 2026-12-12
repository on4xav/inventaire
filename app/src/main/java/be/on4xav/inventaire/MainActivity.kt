package be.on4xav.inventaire

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Matrix
import android.media.AudioManager
import android.media.ToneGenerator
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.text.InputType
import android.util.Size
import android.view.KeyEvent
import android.view.View
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.ArrayAdapter
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.RadioGroup
import android.widget.ScrollView
import java.util.Locale
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.camera.core.Camera
import androidx.camera.core.CameraSelector
import androidx.camera.core.ExperimentalGetImage
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageCapture
import androidx.camera.core.ImageCaptureException
import androidx.camera.core.ImageProxy
import androidx.camera.core.Preview
import androidx.camera.core.resolutionselector.ResolutionSelector
import androidx.camera.core.resolutionselector.ResolutionStrategy
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.core.text.HtmlCompat
import androidx.core.widget.doAfterTextChanged
import androidx.exifinterface.media.ExifInterface
import be.on4xav.inventaire.databinding.ActivityMainBinding
import com.google.android.material.button.MaterialButton
import com.google.mlkit.vision.barcode.BarcodeScanning
import com.google.mlkit.vision.common.InputImage
import com.google.mlkit.vision.text.TextRecognition
import com.google.mlkit.vision.text.latin.TextRecognizerOptions
import java.io.File
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

/**
 * Inventaire en 3 étapes :
 *   1. scanner l'emplacement  →  2. scanner l'article  →  3. quantité (+ photo)
 * Après validation, on reste dans le même emplacement pour l'article suivant.
 * Tout se fait au clavier ; la caméra ne s'ouvre qu'à la demande (📷 Scanner, 📷 Photo).
 * La liste des saisies, l'export et les réglages sont sur une page séparée (bouton « Liste »).
 */
class MainActivity : AppCompatActivity() {

    private lateinit var b: ActivityMainBinding
    private lateinit var store: InventaireStore
    private lateinit var adaptateur: ArrayAdapter<String>
    private var entrees = mutableListOf<Entree>()
    private val prefs by lazy { getSharedPreferences("reglages", MODE_PRIVATE) }

    // Caméra
    private lateinit var cameraExecutor: ExecutorService
    private var camera: Camera? = null
    private var capture: ImageCapture? = null
    private var lampeAllumee = false
    private val lecteurCodes = BarcodeScanning.getClient()
    private val lecteurTexte = TextRecognition.getClient(TextRecognizerOptions.DEFAULT_OPTIONS)
    private var bip: ToneGenerator? = null

    // Photos
    private var photoPourId: String? = null      // photo à ajouter à une saisie existante
    private var photoEnCours = false

    // Envoi vers le Raspberry
    private lateinit var synchro: Synchro
    private lateinit var decouverte: Decouverte
    private val synchroExecutor = Executors.newSingleThreadExecutor()
    @Volatile private var synchroEnCours = false
    private var etatSynchro = ""
    private val minuterie = Handler(Looper.getMainLooper())
    private val synchroPeriodique = object : Runnable {
        override fun run() {
            lancerSynchro()
            minuterie.postDelayed(this, 30_000)
        }
    }

    // Saisie en cours
    private var etape = 1
    private var refCourante = ""
    private var sourceRef = "manuel"
    private var emplCourant = ""
    private var recomptageEnCours: Recomptage? = null  // demande de recomptage en train d'être faite
    private var dernierEmplacement = ""
    private var siteCourant: String? = null   // magasin ou depot : demandé à chaque lancement
    private var modeTexteArticle = false
    private var modeTexteEmplacement = false
    private var uniteCourante = Entree.PIECE

    // Catégories et prix
    private var categorieActive: String? = null   // inventaire par catégorie (null = toutes)
    private var catArticle = ""                   // catégorie de l'article à l'étape 3
    private var affichees = listOf<Entree>()      // saisies affichées dans la liste (filtrées)
    private lateinit var suggestions: AdaptateurSuggestions

    // Pages : accueil, inventaire (scan), liste des saisies, emplacements
    private enum class Page { ACCUEIL, SCAN, LISTE, EMPLACEMENTS }
    private var page = Page.ACCUEIL
    private var retourListe = Page.SCAN           // page à retrouver en quittant la liste
    private lateinit var adaptateurEmplacements: ArrayAdapter<String>
    private var listeEmplacementsAffichee = listOf<String>()

    // Etat partagé avec le fil d'analyse caméra
    @Volatile private var modeTexte = false
    @Volatile private var enPause = false          // pas de lecture (étape 3, liste ouverte…)
    @Volatile private var demandeLecture = false   // mode texte : lire la prochaine image
    @Volatile private var ignorerAvant = 0L        // petit délai après un changement d'étape
    @Volatile private var listeOuverte = false
    @Volatile private var cameraOuverte = false
    @Volatile private var cameraPourPhoto = false
    private var photoDemandee = false             // mémorisé pendant la demande d'autorisation
    private var photoPossible = true

    private val demandePermission =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { ok ->
            if (ok) ouvrirCamera(photoDemandee)
            else Toast.makeText(this, "La caméra est nécessaire pour scanner", Toast.LENGTH_LONG).show()
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        b = ActivityMainBinding.inflate(layoutInflater)
        setContentView(b.root)

        store = InventaireStore(filesDir)
        decouverte = Decouverte(this)
        synchro = Synchro(store, prefs, decouverte)
        cameraExecutor = Executors.newSingleThreadExecutor()
        bip = try { ToneGenerator(AudioManager.STREAM_NOTIFICATION, 90) } catch (e: Exception) { null }

        dernierEmplacement = prefs.getString(CLE_DERNIER_EMPL, "").orEmpty()
        modeTexteArticle = prefs.getBoolean(CLE_MODE_ARTICLE, false)
        modeTexteEmplacement = prefs.getBoolean(CLE_MODE_EMPL, true) // emplacement : texte par défaut
        uniteCourante = Entree.uniteValide(prefs.getString(CLE_UNITE, Entree.PIECE))
        categorieActive = prefs.getString(CLE_CAT_ACTIVE, null)?.takeIf { it.isNotEmpty() }

        adaptateur = ArrayAdapter(this, android.R.layout.simple_list_item_1, mutableListOf())
        b.liste.adapter = adaptateur

        // --- page scan
        b.groupeMode.addOnButtonCheckedListener { _, id, coche ->
            if (!coche) return@addOnButtonCheckedListener
            val texte = (id == b.btnModeTexte.id)
            if (etape == 1) { modeTexteEmplacement = texte; prefs.edit().putBoolean(CLE_MODE_EMPL, texte).apply() }
            if (etape == 2) { modeTexteArticle = texte; prefs.edit().putBoolean(CLE_MODE_ARTICLE, texte).apply() }
            modeTexte = texte
            demandeLecture = false
            majStatut()
        }
        b.btnLire.setOnClickListener { declencherLecture() }
        b.btnLampe.setOnClickListener {
            lampeAllumee = !lampeAllumee
            camera?.cameraControl?.enableTorch(lampeAllumee)
        }
        b.btnPhoto.setOnClickListener { ouvrirCamera(photo = true) }
        b.btnCapture.setOnClickListener { prendrePhoto() }
        b.btnScanner.setOnClickListener { ouvrirCamera(photo = false) }
        b.btnFermerCamera.setOnClickListener { fermerCamera() }
        b.preview.setOnClickListener { if (cameraPourPhoto) prendrePhoto() else declencherLecture() }

        // Propositions pendant la frappe (référence + nom de l'article, ou emplacements connus)
        suggestions = AdaptateurSuggestions(this)
        b.champ.setAdapter(suggestions)
        b.champ.setOnClickListener { if (etape == 1) montrerTousLesEmplacements() }
        b.champ.setOnItemClickListener { _, _, position, _ ->
            b.champ.setText(suggestions.getItem(position).valeur, false)
            suivant() // une proposition choisie = on passe directement à l'étape suivante
        }
        b.champ.setOnEditorActionListener { _, action, _ ->
            if (action == EditorInfo.IME_ACTION_NEXT || action == EditorInfo.IME_ACTION_DONE) { suivant(); true } else false
        }
        b.btnMemeEmplacement.setOnClickListener {
            emplCourant = dernierEmplacement
            allerEtape(2)
        }
        b.btnMoins.setOnClickListener { changerQuantite(-1) }
        b.btnPlus.setOnClickListener { changerQuantite(+1) }
        b.quantite.setOnEditorActionListener { _, action, _ ->
            if (action == EditorInfo.IME_ACTION_DONE) { valider(); true } else false
        }
        b.parCarton.setOnEditorActionListener { _, action, _ ->
            if (action == EditorInfo.IME_ACTION_DONE) { valider(); true } else false
        }
        b.sousPieces.setOnEditorActionListener { _, action, _ ->
            if (action == EditorInfo.IME_ACTION_DONE) { valider(); true } else false
        }
        b.quantite.doAfterTextChanged { majEquivalent() }
        b.parCarton.doAfterTextChanged { majEquivalent() }
        b.cartonsParGros.doAfterTextChanged { majEquivalent() }
        b.parPalette.doAfterTextChanged { majEquivalent() }
        b.prix.doAfterTextChanged { majValeur() }
        b.prix.setOnEditorActionListener { _, action, _ ->
            if (action == EditorInfo.IME_ACTION_DONE) { valider(); true } else false
        }
        b.btnCategorie.setOnClickListener {
            choisirCategorie("Inventaire de quelle catégorie ?", avecToutes = true, actuelle = categorieActive) { cat ->
                changerCategorieActive(cat)
            }
        }
        b.btnCatArticle.setOnClickListener {
            choisirCategorie("Catégorie de $refCourante", avecToutes = false, actuelle = catArticle) { cat ->
                catArticle = cat.orEmpty()
                majCatArticle()
                majRecap()
            }
        }
        b.groupeUnite.addOnButtonCheckedListener { _, id, coche ->
            if (!coche) return@addOnButtonCheckedListener
            uniteCourante = when (id) {
                b.btnUnitePalette.id -> Entree.PALETTE
                b.btnUniteGros.id -> Entree.GROS
                b.btnUniteCarton.id -> Entree.CARTON
                else -> Entree.PIECE
            }
            prefs.edit().putString(CLE_UNITE, uniteCourante).apply()
            majUnite()
        }
        b.btnRetour.setOnClickListener { if (etape > 1) allerEtape(etape - 1) }
        b.btnSuivant.setOnClickListener { suivant() }
        b.btnListe.setOnClickListener { afficherListe(true) }
        b.btnAccueil.setOnClickListener { afficherPage(Page.ACCUEIL) }
        // Pavés verts : toucher une étape déjà faite pour la refaire (changer d'emplacement, d'article)
        b.etape1.setOnClickListener { if (etape > 1) refaireEtape(1) }
        b.etape2.setOnClickListener { if (etape > 2) refaireEtape(2) }

        // --- page accueil
        b.btnAccueilInventaire.setOnClickListener {
            if (siteCourant == null) choisirSite { afficherPage(Page.SCAN) } else afficherPage(Page.SCAN)
        }
        b.btnAccueilEmplacements.setOnClickListener { afficherPage(Page.EMPLACEMENTS) }
        b.btnAccueilListe.setOnClickListener { afficherPage(Page.LISTE) }
        b.btnAccueilRecomptages.setOnClickListener { choisirRecomptage() }
        b.btnAccueilSynchro.setOnClickListener { lancerSynchro(manuel = true) }
        b.btnAccueilReglages.setOnClickListener { reglages() }
        b.btnAccueilSite.setOnClickListener { choisirSite() }

        // --- page emplacements
        adaptateurEmplacements = ArrayAdapter(this, android.R.layout.simple_list_item_1, mutableListOf())
        b.listeEmplacements.adapter = adaptateurEmplacements
        b.btnFermerEmplacements.setOnClickListener { afficherPage(Page.ACCUEIL) }
        b.btnAjouterEmplacement.setOnClickListener { ajouterEmplacementSaisi() }
        b.nouvelEmplacement.setOnEditorActionListener { _, action, _ ->
            if (action == EditorInfo.IME_ACTION_DONE) { ajouterEmplacementSaisi(); true } else false
        }
        b.btnSerieEmplacements.setOnClickListener { creerSerieEmplacements() }
        b.listeEmplacements.setOnItemClickListener { _, _, position, _ ->
            listeEmplacementsAffichee.getOrNull(position)?.let { actionEmplacement(it) }
        }
        b.compteur.setOnClickListener { lancerSynchro() }

        // --- page liste
        b.btnFermerListe.setOnClickListener { afficherPage(retourListe) }
        b.liste.setOnItemClickListener { _, _, position, _ -> modifier(position) }
        b.liste.setOnItemLongClickListener { _, _, position, _ -> supprimer(position); true }
        b.btnPartager.setOnClickListener { partager() }
        b.btnNouveau.setOnClickListener { nouvelInventaire() }
        b.btnReglages.setOnClickListener { reglages() }
        b.compteurListe.setOnClickListener { lancerSynchro() }
        b.btnNonComptes.setOnClickListener { afficherNonComptes() }
        b.btnCategories.setOnClickListener { gererCategories() }

        // Bouton « retour » d'Android : liste → scan, puis étape précédente
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                when {
                    cameraOuverte -> fermerCamera()
                    page == Page.LISTE -> afficherPage(retourListe)
                    page == Page.EMPLACEMENTS -> afficherPage(Page.ACCUEIL)
                    page == Page.SCAN && etape > 1 -> allerEtape(etape - 1)
                    page == Page.SCAN -> afficherPage(Page.ACCUEIL)
                    else -> { isEnabled = false; onBackPressedDispatcher.onBackPressed() }
                }
            }
        })

        rafraichirListe()
        listeOuverte = true // l'appli démarre sur l'accueil
        // après une rotation d'écran on garde le site ; au lancement, on le demande
        if (savedInstanceState != null) siteCourant = prefs.getString(CLE_SITE, null)
        allerEtape(1)
        afficherPage(Page.ACCUEIL)
        majSite()
        if (siteCourant == null) choisirSite()
    }

    // ---------- Site de l'inventaire (magasin / dépôt) ----------

    private fun nomSite(s: String?) = when (s) { "magasin" -> "🏪 Magasin"; "depot" -> "🏭 Dépôt"; else -> "—" }

    /** L'emplacement est-il proposé sur le site choisi ? (site inconnu = proposé partout) */
    private fun duSite(empl: String): Boolean {
        val s = siteCourant ?: return true
        return store.siteDe(empl)?.let { it == s } ?: true
    }

    /** Titre suivi du lieu de l'inventaire en plus petit (ex. « ② Article  · 🏪 Magasin »). */
    private fun avecSite(titre: String, taille: Float = 0.62f): CharSequence {
        val s = siteCourant ?: return titre
        val suite = "  · ${nomSite(s)}"
        return android.text.SpannableString(titre + suite).apply {
            setSpan(android.text.style.RelativeSizeSpan(taille), titre.length, length, 0)
            setSpan(android.text.style.ForegroundColorSpan(0xFF7A5200.toInt()), titre.length, length, 0)
        }
    }

    /** Le recomptage est-il à faire sur le site choisi ? (site envoyé par le serveur, sinon celui de l'emplacement) */
    private fun recomptageIci(r: Recomptage): Boolean {
        val s = siteCourant ?: return true
        val site = r.site.ifEmpty { store.siteDe(r.emplacement).orEmpty() }
        return site.isEmpty() || site == s
    }

    private fun majSite() {
        b.accueilTitre.text = avecSite("Inventaire", 0.6f)
        b.titreEtape.text = avecSite(when (etape) { 1 -> "① Emplacement"; 2 -> "② Article"; else -> "③ Quantité" })
        b.btnAccueilSite.text = if (siteCourant == null) "📍   Choisir le site"
        else "📍   Inventaire au ${nomSite(siteCourant).substringAfter(' ').lowercase(Locale.FRANCE)}  (changer)"
    }

    private fun choisirSite(ensuite: (() -> Unit)? = null) {
        val cles = listOf("magasin", "depot")
        val dernier = prefs.getString(CLE_SITE, null)
        val adaptateur = object : ArrayAdapter<String>(this, android.R.layout.simple_list_item_1, cles.map { nomSite(it) }) {
            override fun getView(position: Int, convertView: View?, parent: android.view.ViewGroup): View =
                (super.getView(position, convertView, parent) as android.widget.TextView).apply {
                    textSize = 26f
                    setTypeface(typeface, android.graphics.Typeface.BOLD)
                    setPadding(48, 44, 48, 44)
                    setBackgroundColor(if (cles[position] == dernier) 0xFFE3EBF7.toInt() else 0)
                }
        }
        AlertDialog.Builder(this)
            .setTitle("Où faites-vous l'inventaire ?")
            .setCancelable(false)
            .setAdapter(adaptateur) { _, i ->
                siteCourant = cles[i]
                prefs.edit().putString(CLE_SITE, cles[i]).apply()
                // l'emplacement mémorisé appartient à l'autre site : on l'oublie
                if (emplCourant.isNotEmpty() && !duSite(emplCourant)) emplCourant = ""
                if (dernierEmplacement.isNotEmpty() && !duSite(dernierEmplacement)) dernierEmplacement = ""
                // un seul emplacement sur ce site : il est proposé d'office
                val ici = store.emplacements().filter { e -> store.siteDe(e) == cles[i] }
                if (ici.size == 1) { dernierEmplacement = ici[0]; if (etape == 1) emplCourant = ici[0] }
                prefs.edit().putString(CLE_DERNIER_EMPL, dernierEmplacement).apply()
                majSite()
                if (etape == 1) allerEtape(1)
                rafraichirListe()
                Toast.makeText(this, nomSite(cles[i]), Toast.LENGTH_SHORT).show()
                ensuite?.invoke()
            }
            .show()
    }

    /** Revient à une étape déjà faite avec le champ vide, pour saisir une autre valeur. */
    private var refaireEnCours = false   // champ vidé pour changer : vide + Suivant = on garde l'ancienne valeur

    private fun refaireEtape(n: Int) {
        allerEtape(n)
        refaireEnCours = true
        b.champ.setText("", false) // l'ancienne valeur reste en mémoire tant qu'on n'en choisit pas une autre
        b.statut.text = if (n == 1) "Choisissez le nouvel emplacement" else "Saisissez l'article"
    }

    // ---------- Pages ----------

    private fun afficherPage(p: Page) {
        if (p != Page.SCAN && cameraOuverte) fermerCamera(redonnerFocus = false)
        if (p == Page.LISTE && page != Page.LISTE) retourListe = if (page == Page.SCAN) Page.SCAN else Page.ACCUEIL
        page = p
        listeOuverte = p != Page.SCAN // hors de l'écran d'inventaire : pas de lecture caméra ni de touches volume
        cacherClavier()
        b.champ.dismissDropDown()
        b.pageAccueil.visibility = if (p == Page.ACCUEIL) View.VISIBLE else View.GONE
        b.pageScan.visibility = if (p == Page.SCAN) View.VISIBLE else View.GONE
        b.pageListe.visibility = if (p == Page.LISTE) View.VISIBLE else View.GONE
        b.pageEmplacements.visibility = if (p == Page.EMPLACEMENTS) View.VISIBLE else View.GONE
        when (p) {
            Page.ACCUEIL -> rafraichirListe()
            Page.LISTE -> rafraichirListe()
            Page.EMPLACEMENTS -> rafraichirEmplacements()
            Page.SCAN -> {
                if (etape == 1) suggestions.remplacer(emplacementsConnus())
                majStatut()
                focusEtape()
            }
        }
    }

    // ---------- Emplacements préparés ----------

    private fun rafraichirEmplacements() {
        listeEmplacementsAffichee = store.emplacements()
        val compte = entrees.groupingBy { it.emplacement }.eachCount()
        adaptateurEmplacements.clear()
        adaptateurEmplacements.addAll(listeEmplacementsAffichee.map { e ->
            val n = compte[e] ?: 0
            val s = when (store.siteDe(e)) { "magasin" -> "🏪 "; "depot" -> "🏭 "; else -> "" }
            s + if (n > 0) "$e      ($n saisie${if (n > 1) "s" else ""})" else e
        })
        adaptateurEmplacements.notifyDataSetChanged()
        b.infoEmplacements.text = if (listeEmplacementsAffichee.isEmpty())
            "Aucun emplacement préparé. Ajoutez-les ici avant l'inventaire : ils seront proposés à l'étape ① Emplacement."
        else "${listeEmplacementsAffichee.size} emplacement(s) — touchez une ligne pour renommer ou supprimer" +
            (siteCourant?.let { "\nLes nouveaux sont ajoutés au ${nomSite(it).substringAfter(' ').lowercase(Locale.FRANCE)}." } ?: "")
    }

    private fun ajouterEmplacementSaisi() {
        val nom = b.nouvelEmplacement.text?.toString()?.trim().orEmpty()
        if (nom.isEmpty()) return
        if (store.ajouterEmplacements(listOf(nom), siteCourant ?: "depot") == 0)
            Toast.makeText(this, "« $nom » existe déjà", Toast.LENGTH_SHORT).show()
        else Toast.makeText(this, "✔ $nom ajouté", Toast.LENGTH_SHORT).show()
        b.nouvelEmplacement.setText("")
        rafraichirEmplacements()
    }

    /** Série d'emplacements : préfixe + numéros de… à… (ex. « A- » de 1 à 20 → A-1 … A-20). */
    private fun creerSerieEmplacements() {
        val marge = (16 * resources.displayMetrics.density).toInt()
        val prefixe = EditText(this).apply {
            hint = "Début du nom (ex. A- ou Rayon )"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS
        }
        val de = EditText(this).apply { hint = "De (ex. 1)"; inputType = InputType.TYPE_CLASS_NUMBER }
        val a = EditText(this).apply { hint = "À (ex. 20)"; inputType = InputType.TYPE_CLASS_NUMBER }
        val zeros = android.widget.CheckBox(this).apply { text = "Numéros sur 2 chiffres (01, 02…)" }
        val boite = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(marge, marge / 2, marge, 0)
            addView(prefixe); addView(de); addView(a); addView(zeros)
        }
        AlertDialog.Builder(this)
            .setTitle("Créer une série d'emplacements")
            .setView(boite)
            .setPositiveButton("Créer") { _, _ ->
                val p = prefixe.text.toString()
                val n1 = de.text.toString().toIntOrNull()
                val n2 = a.text.toString().toIntOrNull()
                if (n1 == null || n2 == null || n2 < n1 || n2 - n1 > 499) {
                    Toast.makeText(this, "Numéros invalides (500 maximum)", Toast.LENGTH_LONG).show()
                    return@setPositiveButton
                }
                val noms = (n1..n2).map { n -> p + if (zeros.isChecked) n.toString().padStart(2, '0') else n.toString() }
                val ajoutes = store.ajouterEmplacements(noms, siteCourant ?: "depot")
                Toast.makeText(this, "✔ $ajoutes emplacement(s) ajouté(s) : ${noms.first()} … ${noms.last()}",
                    Toast.LENGTH_LONG).show()
                rafraichirEmplacements()
            }
            .setNegativeButton("Annuler", null)
            .show()
    }

    private fun actionEmplacement(nom: String) {
        AlertDialog.Builder(this)
            .setTitle(nom)
            .setItems(arrayOf("Renommer", "Supprimer de la liste")) { _, choix ->
                if (choix == 0) {
                    val champ = EditText(this).apply {
                        setText(nom); selectAll(); maxLines = 1
                        inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS
                    }
                    val marge = (16 * resources.displayMetrics.density).toInt()
                    AlertDialog.Builder(this)
                        .setTitle("Renommer « $nom »")
                        .setMessage("Les saisies de l'inventaire en cours à cet emplacement seront aussi modifiées.")
                        .setView(LinearLayout(this).apply { setPadding(marge, marge / 2, marge, 0); addView(champ) })
                        .setPositiveButton("Renommer") { _, _ ->
                            val nouveau = champ.text.toString().trim()
                            if (nouveau.isNotEmpty() && nouveau != nom) {
                                store.renommerEmplacement(nom, nouveau)
                                if (dernierEmplacement == nom) {
                                    dernierEmplacement = nouveau
                                    prefs.edit().putString(CLE_DERNIER_EMPL, nouveau).apply()
                                }
                                if (emplCourant == nom) emplCourant = nouveau
                                rafraichirListe()
                                rafraichirEmplacements()
                                lancerSynchro()
                            }
                        }
                        .setNegativeButton("Annuler", null)
                        .show()
                } else {
                    AlertDialog.Builder(this)
                        .setTitle("Supprimer « $nom » ?")
                        .setMessage("Il ne sera plus proposé. Les saisies déjà faites à cet emplacement ne changent pas.")
                        .setPositiveButton("Supprimer") { _, _ -> store.supprimerEmplacement(nom); rafraichirEmplacements() }
                        .setNegativeButton("Annuler", null)
                        .show()
                }
            }
            .setNegativeButton("Fermer", null)
            .show()
    }

    /** Etape ① : ouvre la liste complète des emplacements sous le champ. */
    private fun montrerTousLesEmplacements() {
        if (etape != 1 || page != Page.SCAN || cameraOuverte) return
        // toujours la liste complète, même si le champ contient déjà un emplacement (taper filtre ensuite)
        suggestions.remplacer(emplacementsConnus())
        suggestions.filter.filter("") { n -> if (n > 0 && etape == 1 && page == Page.SCAN) b.champ.showDropDown() }
    }

    // ---------- Etapes ----------

    private fun allerEtape(n: Int) {
        refaireEnCours = false
        if (n < 3) recomptageEnCours = null // on quitte le recomptage en changeant d'article / d'emplacement
        if (cameraOuverte) fermerCamera(redonnerFocus = false)
        etape = n
        demandeLecture = false
        ignorerAvant = SystemClock.elapsedRealtime() + 900 // évite de relire le code de l'étape précédente

        when (n) {
            1 -> {
                b.titreEtape.text = avecSite("① Emplacement")
                b.champLayout.hint = "Emplacement (rayon, étagère…)"
                b.champ.setText(emplCourant, false)
                suggestions.remplacer(emplacementsConnus())
                suggestions.toutSiVide = true
                modeTexte = modeTexteEmplacement
            }
            2 -> {
                b.titreEtape.text = avecSite("② Article")
                b.champLayout.hint = "Référence de l'article"
                b.champ.setText(refCourante, false)
                suggestions.remplacer(articlesConnus())
                suggestions.toutSiVide = false
                modeTexte = modeTexteArticle
            }
            3 -> {
                b.titreEtape.text = avecSite("③ Quantité")
                b.quantite.setText("1")
                b.parCarton.setText(store.parCarton(refCourante)?.toString() ?: "")
                b.cartonsParGros.setText(store.cartonsParGros(refCourante)?.toString() ?: "")
                b.parPalette.setText(store.parPalette(refCourante)?.toString() ?: "")
                val fiche = store.fiche(refCourante)
                catArticle = fiche?.categorie?.takeIf { it.isNotEmpty() } ?: categorieActive.orEmpty()
                b.prix.setText(fiche?.prix?.takeIf { it > 0 }?.let { prixSaisie(it) } ?: "")
                majCatArticle()
                b.sousPieces.setText("")
                b.groupeUnite.check(
                    when (uniteCourante) {
                        Entree.PALETTE -> b.btnUnitePalette.id
                        Entree.GROS -> b.btnUniteGros.id
                        Entree.CARTON -> b.btnUniteCarton.id
                        else -> b.btnUnitePiece.id
                    }
                )
                majUnite()
                majRecap()
            }
        }
        if (n < 3) b.groupeMode.check(if (modeTexte) b.btnModeTexte.id else b.btnModeCode.id)
        enPause = false

        val scan = if (n < 3) View.VISIBLE else View.GONE
        b.zoneChamp.visibility = scan
        b.zoneQuantite.visibility = if (n == 3) View.VISIBLE else View.GONE
        b.btnMemeEmplacement.visibility =
            if (n == 1 && dernierEmplacement.isNotEmpty()) View.VISIBLE else View.GONE
        b.btnMemeEmplacement.text = "↺ Reprendre : $dernierEmplacement"
        b.btnRetour.visibility = if (n == 1) View.GONE else View.VISIBLE
        b.btnRetour.text = if (n == 2) "‹ Emplacement" else "‹ Article"
        b.btnSuivant.text = if (n == 3) "✔ VALIDER" else "Suivant ›"
        val rc = recomptageEnCours
        b.bandeauRecomptage.visibility = if (rc != null && n == 3) View.VISIBLE else View.GONE
        if (rc != null) b.bandeauRecomptage.text = "⚠ RECOMPTAGE demandé\nComptez TOUT le stock de ${rc.reference} " +
            "à « ${rc.emplacement.ifEmpty { "sans emplacement" }} ». Ce comptage remplacera l'ancien." +
            if (rc.motif.isNotEmpty()) "\n(${rc.motif})" else ""

        majEtapes()
        majStatut()
        focusEtape()
    }

    /** Place le curseur dans le bon champ et ouvre le clavier. */
    private fun focusEtape() {
        val champ: EditText = if (etape == 3) b.quantite else b.champ
        champ.requestFocus()
        champ.selectAll()
        champ.postDelayed({
            if (!cameraOuverte && !listeOuverte) {
                getSystemService(InputMethodManager::class.java)?.showSoftInput(champ, InputMethodManager.SHOW_IMPLICIT)
                if (etape == 1) montrerTousLesEmplacements()
            }
        }, 250)
    }

    /** Articles connus (fiches du téléphone et du serveur + références déjà saisies), avec leur nom. */
    private fun articlesConnus(): List<Suggestion> {
        val fiches = store.fiches()
        val refs = (fiches.keys + entrees.map { it.reference }).distinct()
        return refs.sortedBy { it.lowercase(Locale.FRANCE) }.map { r ->
            val f = fiches[r]
            Suggestion(r, listOfNotNull(f?.nom?.takeIf { it.isNotEmpty() }, f?.categorie?.takeIf { it.isNotEmpty() })
                .joinToString(" · "))
        }
    }

    /** Emplacements déjà utilisés ou notés comme emplacement habituel sur les fiches. */
    private fun emplacementsConnus(): List<Suggestion> {
        val tous = store.emplacements()
        val prepares = tous.filter { duSite(it) }   // seulement ceux du site choisi (magasin / dépôt)
        val autres = (entrees.map { it.emplacement } + store.fiches().values.map { it.emplacement })
            .filter { it.isNotBlank() && it !in tous && duSite(it) }.distinct().sortedWith(ordreNaturel)
        val compte = entrees.groupingBy { it.emplacement }.eachCount()
        return (prepares + autres).map { e ->
            val n = compte[e] ?: 0
            Suggestion(e, if (n > 0) "$n saisie${if (n > 1) "s" else ""}" else if (e in prepares) "" else "(hors liste)")
        }
    }

    private fun suivant() {
        b.champ.dismissDropDown()
        when (etape) {
            1 -> {
                val v = b.champ.text?.toString()?.trim().orEmpty() // vide = sans emplacement
                if (v.isEmpty() && refaireEnCours) { allerEtape(2); return } // rien choisi : on garde l'emplacement
                emplCourant = emplacementConnuOuCree(v)
                allerEtape(2)
            }
            2 -> {
                val v = b.champ.text?.toString()?.trim().orEmpty()
                if (v.isEmpty() && refaireEnCours && refCourante.isNotEmpty()) { allerEtape(3); return }
                if (v.isEmpty()) {
                    Toast.makeText(this, "Scannez ou tapez la référence de l'article", Toast.LENGTH_SHORT).show()
                    return
                }
                val ref = articleDepuis(v) // code-barres tapé ou scanné par un lecteur externe
                if (ref != refCourante) sourceRef = "manuel"
                refCourante = ref
                allerEtape(3)
            }
            3 -> valider()
        }
    }

    /** Emplacement de la liste (avec son orthographe) ; s'il n'existe pas encore, il est créé (et envoyé au serveur). */
    private fun emplacementConnuOuCree(v: String): String {
        if (v.isEmpty()) return v
        store.emplacements().firstOrNull { it.equals(v, ignoreCase = true) }?.let {
            if (!duSite(it)) Toast.makeText(this, "⚠ « $it » est un emplacement du " +
                nomSite(store.siteDe(it)).substringAfter(' ').lowercase(Locale.FRANCE), Toast.LENGTH_LONG).show()
            return it
        }
        store.ajouterEmplacements(listOf(v), siteCourant ?: "depot")
        Toast.makeText(this, "📍 Nouvel emplacement « $v » créé (${nomSite(siteCourant ?: "depot")})", Toast.LENGTH_SHORT).show()
        lancerSynchro()
        return v
    }

    /** Une valeur vient d'être lue par la caméra (code-barres ou texte). */
    private fun valeurLue(valeur: String, source: String) {
        signaler()
        fermerCamera(redonnerFocus = false)
        when (etape) {
            1 -> { emplCourant = emplacementConnuOuCree(valeur); allerEtape(2) }
            2 -> { refCourante = articleDepuis(valeur); sourceRef = source; allerEtape(3) }
        }
    }

    /** Un code-barres d'article (défini sur le serveur) est remplacé par la référence de l'article. */
    private fun articleDepuis(valeur: String): String {
        val ref = store.referenceParCode(valeur) ?: return valeur
        if (ref != valeur) Toast.makeText(this, "Code-barres $valeur → $ref", Toast.LENGTH_SHORT).show()
        return ref
    }

    /** Les 3 pavés en haut : bleu = étape en cours, vert = fait (avec la valeur lue), gris = à venir. */
    private fun majEtapes() {
        val rayon = 10 * resources.displayMetrics.density
        fun pave(v: android.widget.TextView, num: Int, libelle: String, valeur: String) {
            val (fond, texte) = when {
                num == etape -> Pair(Color.parseColor("#1F5FAD"), Color.WHITE)
                num < etape -> Pair(Color.parseColor("#2E7D32"), Color.WHITE)
                else -> Pair(Color.parseColor("#E0E0E0"), Color.parseColor("#757575"))
            }
            v.background = GradientDrawable().apply { cornerRadius = rayon; setColor(fond) }
            v.setTextColor(texte)
            v.text = if (num < etape) "✓ $libelle ✎\n$valeur" else "${"①②③"[num - 1]} $libelle"
        }
        pave(b.etape1, 1, "Emplacement", emplCourant.ifEmpty { "(aucun)" })
        pave(b.etape2, 2, "Article", refCourante)
        pave(b.etape3, 3, "Quantité", "")
    }

    private fun majUnite() {
        val palette = uniteCourante == Entree.PALETTE
        val gros = uniteCourante == Entree.GROS
        val piece = uniteCourante == Entree.PIECE
        b.zoneParPalette.visibility = if (palette) View.VISIBLE else View.GONE
        // palette : « cartons par gros carton » seulement si l'article a des gros cartons (sinon palette de cartons)
        b.zoneCartonsParGros.visibility = if (gros || palette) View.VISIBLE else View.GONE
        b.cartonsParGros.hint = if (palette) "aucun" else "?"  // palette de cartons : laisser vide
        b.zoneParCarton.visibility = if (piece) View.GONE else View.VISIBLE
        b.zoneSousPieces.visibility = if (piece) View.VISIBLE else View.GONE
        majEquivalent()
    }

    private fun majEquivalent() {
        val q = b.quantite.text?.toString()?.toIntOrNull() ?: 0
        val pc = b.parCarton.text?.toString()?.toIntOrNull() ?: 0
        val pg = b.cartonsParGros.text?.toString()?.toIntOrNull() ?: 0
        val pp = b.parPalette.text?.toString()?.toIntOrNull() ?: 0
        b.labelParPalette.text = if (pg > 0) "Gros cartons par palette :" else "Cartons par palette :"
        val (texte, ok) = when (uniteCourante) {
            Entree.PALETTE -> when {
                pp <= 0 -> Pair(if (pg > 0) "Combien de gros cartons sur une palette ?" else "Combien de cartons sur une palette ?", false)
                pc <= 0 -> Pair("Combien de pièces dans un carton ?", false)
                pg > 0 -> Pair("$q × $pp gros ctn × $pg cartons × $pc pièces = ${q * pp * pg * pc} pièces", true)
                else -> Pair("$q × $pp cartons × $pc pièces = ${q * pp * pc} pièces", true)
            }
            Entree.GROS -> when {
                pg <= 0 -> Pair("Combien de cartons dans un gros carton ?", false)
                pc <= 0 -> Pair("Combien de pièces dans un carton ?", false)
                else -> Pair("$q × $pg cartons × $pc pièces = ${q * pg * pc} pièces", true)
            }
            Entree.CARTON ->
                if (pc > 0) Pair("= ${q * pc} pièces", true) else Pair("Combien de pièces dans un carton ?", false)
            else -> Pair("", true)
        }
        b.equivalent.text = texte
        b.equivalent.setTextColor(Color.parseColor(if (ok) "#2E7D32" else "#E07A1F"))
        majValeur()
    }

    /** Pièces représentées par la saisie en cours (étape 3). */
    private fun piecesEnCours(): Int {
        val q = b.quantite.text?.toString()?.toIntOrNull() ?: 0
        val pc = b.parCarton.text?.toString()?.toIntOrNull() ?: 0
        val pg = b.cartonsParGros.text?.toString()?.toIntOrNull() ?: 0
        val pp = b.parPalette.text?.toString()?.toIntOrNull() ?: 0
        return when (uniteCourante) {
            Entree.PALETTE -> q * pp * (if (pg > 0) pg else 1) * pc
            Entree.GROS -> q * pg * pc
            Entree.CARTON -> q * pc
            else -> q
        }
    }

    private fun majValeur() {
        val prix = lirePrix(b.prix.text?.toString())
        b.valeur.text = when {
            prix == null -> "Prix invalide"
            prix <= 0 -> "Prix inconnu (facultatif)"
            else -> "Valeur : ${euros(piecesEnCours() * prix)}"
        }
        b.valeur.setTextColor(Color.parseColor(if (prix != null && prix > 0) "#1F5FAD" else "#9E9E9E"))
    }

    private fun prixSaisie(v: Double) = String.format(Locale.FRANCE, "%.2f", v)

    private fun majCatArticle() {
        b.btnCatArticle.text = "Catégorie : ${catArticle.ifEmpty { "(aucune)" }}  ▾"
    }

    private fun majCategorieBouton() {
        b.btnCategorie.text = if (categorieActive == null) "Catégorie : toutes  ▾" else "Inventaire de : $categorieActive  ▾"
    }

    private fun majRecap() {
        val tout = entrees.filter { it.reference == refCourante }
        val ici = tout.filter { it.emplacement == emplCourant }
        val sb = StringBuilder()
        sb.append("Emplacement : <b>${if (emplCourant.isEmpty()) "(aucun)" else html(emplCourant)}</b><br>")
        sb.append("Article : <b>${html(refCourante)}</b>")
        val fiche = store.fiche(refCourante)
        if (!fiche?.nom.isNullOrEmpty()) sb.append("<br><i>${html(fiche!!.nom)}</i>")
        val habituel = fiche?.emplacement.orEmpty()
        if (habituel.isNotEmpty() && habituel != emplCourant)
            sb.append("<br><font color='#757575'>Rangé d'habitude en : ${html(habituel)}</font>")
        val cat = categorieActive
        if (cat != null && catArticle.isNotEmpty() && catArticle != cat)
            sb.append("<br><font color='#C62828'>⚠ Article rangé dans « ${html(catArticle)} », pas dans « ${html(cat)} »</font>")
        if (tout.isNotEmpty()) {
            sb.append("<br><font color='#E07A1F'>Déjà compté : ${resumePieces(tout)}")
            if (ici.isNotEmpty() && ici.size < tout.size) sb.append("<br>dont ici : ${resumePieces(ici)}")
            sb.append("</font>")
        }
        b.recap.text = HtmlCompat.fromHtml(sb.toString(), HtmlCompat.FROM_HTML_MODE_LEGACY)
    }

    private fun html(s: String) = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    // ---------- Caméra (à la demande) ----------

    private var fournisseurCamera: ProcessCameraProvider? = null

    private fun ouvrirCamera(photo: Boolean) {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            photoDemandee = photo
            demandePermission.launch(Manifest.permission.CAMERA)
            return
        }
        cacherClavier()
        cameraPourPhoto = photo
        cameraOuverte = true
        enPause = false
        demandeLecture = false
        ignorerAvant = SystemClock.elapsedRealtime() + 500
        b.zoneCamera.visibility = View.VISIBLE
        b.zoneFormulaire.visibility = View.GONE
        b.zoneNavigation.visibility = View.GONE
        b.groupeMode.visibility = if (photo) View.GONE else View.VISIBLE
        if (!photo) b.groupeMode.check(if (modeTexte) b.btnModeTexte.id else b.btnModeCode.id)
        majStatut()
        demarrerCamera()
    }

    private fun fermerCamera(redonnerFocus: Boolean = true) {
        cameraOuverte = false
        demandeLecture = false
        photoPourId = null
        fournisseurCamera?.unbindAll()
        camera = null
        capture = null
        lampeAllumee = false
        b.zoneCamera.visibility = View.GONE
        b.groupeMode.visibility = View.GONE
        b.zoneFormulaire.visibility = View.VISIBLE
        b.zoneNavigation.visibility = View.VISIBLE
        majStatut()
        if (redonnerFocus && !listeOuverte) focusEtape()
    }

    private fun demarrerCamera() {
        val futur = ProcessCameraProvider.getInstance(this)
        futur.addListener({
            if (!cameraOuverte) return@addListener
            val fournisseur = futur.get()
            fournisseurCamera = fournisseur
            val apercu = Preview.Builder().build().also { it.setSurfaceProvider(b.preview.surfaceProvider) }
            val analyse = ImageAnalysis.Builder()
                .setResolutionSelector(
                    ResolutionSelector.Builder().setResolutionStrategy(
                        ResolutionStrategy(Size(1280, 720), ResolutionStrategy.FALLBACK_RULE_CLOSEST_HIGHER_THEN_LOWER)
                    ).build()
                )
                .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
                .build()
            analyse.setAnalyzer(cameraExecutor) { image -> analyser(image) }
            val prisePhoto = ImageCapture.Builder()
                .setCaptureMode(ImageCapture.CAPTURE_MODE_MINIMIZE_LATENCY)
                .setResolutionSelector(
                    ResolutionSelector.Builder().setResolutionStrategy(
                        ResolutionStrategy(Size(1600, 1200), ResolutionStrategy.FALLBACK_RULE_CLOSEST_LOWER_THEN_HIGHER)
                    ).build()
                )
                .setJpegQuality(80)
                .build()
            try {
                fournisseur.unbindAll()
                camera = fournisseur.bindToLifecycle(this, CameraSelector.DEFAULT_BACK_CAMERA, apercu, analyse, prisePhoto)
                capture = prisePhoto
            } catch (e: Exception) {
                // Caméra trop limitée pour scanner et photographier en même temps : on garde le scan
                try {
                    fournisseur.unbindAll()
                    camera = fournisseur.bindToLifecycle(this, CameraSelector.DEFAULT_BACK_CAMERA, apercu, analyse)
                    capture = null
                    photoPossible = false
                    if (cameraPourPhoto) {
                        Toast.makeText(this, "Photo impossible sur ce téléphone", Toast.LENGTH_LONG).show()
                        fermerCamera()
                    }
                } catch (e2: Exception) {
                    Toast.makeText(this, "Erreur caméra : ${e2.message}", Toast.LENGTH_LONG).show()
                }
            }
            camera?.cameraControl?.enableTorch(lampeAllumee)
        }, ContextCompat.getMainExecutor(this))
    }

    @androidx.annotation.OptIn(ExperimentalGetImage::class)
    private fun analyser(proxy: ImageProxy) {
        val media = proxy.image
        if (media == null || !cameraOuverte || cameraPourPhoto || enPause || listeOuverte ||
            SystemClock.elapsedRealtime() < ignorerAvant ||
            (modeTexte && !demandeLecture)
        ) {
            proxy.close(); return
        }
        val image = InputImage.fromMediaImage(media, proxy.imageInfo.rotationDegrees)
        val etapeLecture = etape

        if (!modeTexte) {
            lecteurCodes.process(image)
                .addOnSuccessListener { codes ->
                    val valeur = codes.firstOrNull { !it.rawValue.isNullOrBlank() }?.rawValue?.trim()
                    // A l'étape 2, on ignore l'étiquette d'emplacement encore visible dans l'image
                    if (valeur != null && !enPause && !modeTexte && etape == etapeLecture &&
                        !(etape == 2 && valeur == emplCourant)
                    ) {
                        enPause = true
                        valeurLue(valeur, "code")
                    }
                }
                .addOnCompleteListener { proxy.close() }
        } else {
            demandeLecture = false
            lecteurTexte.process(image)
                .addOnSuccessListener { resultat ->
                    val lignes = resultat.textBlocks
                        .flatMap { it.lines }
                        .map { it.text.trim() }
                        .filter { it.length >= 2 }
                        .distinct()
                        // les lignes contenant des chiffres (souvent les références) en premier
                        .sortedByDescending { l -> l.any { it.isDigit() } }
                    if (etape == etapeLecture) choisirLigne(lignes)
                }
                .addOnFailureListener { Toast.makeText(this, "Lecture impossible", Toast.LENGTH_SHORT).show() }
                .addOnCompleteListener { proxy.close() }
        }
    }

    private fun declencherLecture() {
        if (!cameraOuverte || cameraPourPhoto) return
        if (modeTexte) {
            b.statut.text = "Lecture du texte…"
            ignorerAvant = 0
            demandeLecture = true
        } else {
            enPause = false
            majStatut()
        }
    }

    /**
     * Touches volume (pratique avec des gants) :
     * caméra ouverte = lire / photographier ; étape 3 = quantité + / − ; étapes 1-2 = ouvrir le scanner.
     */
    override fun onKeyDown(keyCode: Int, event: KeyEvent?): Boolean {
        if (!listeOuverte && (keyCode == KeyEvent.KEYCODE_VOLUME_DOWN || keyCode == KeyEvent.KEYCODE_VOLUME_UP)) {
            when {
                cameraOuverte && cameraPourPhoto -> prendrePhoto()
                cameraOuverte -> declencherLecture()
                etape == 3 -> changerQuantite(if (keyCode == KeyEvent.KEYCODE_VOLUME_UP) +1 else -1)
                else -> ouvrirCamera(photo = false)
            }
            return true
        }
        return super.onKeyDown(keyCode, event)
    }

    private fun choisirLigne(lignes: List<String>) {
        when {
            lignes.isEmpty() -> {
                Toast.makeText(this, "Aucun texte lu, rapprochez-vous", Toast.LENGTH_SHORT).show()
                majStatut()
            }
            lignes.size == 1 -> valeurLue(lignes[0], "texte")
            else -> AlertDialog.Builder(this)
                .setTitle(if (etape == 1) "Quel est l'emplacement ?" else "Quelle est la référence ?")
                .setItems(lignes.toTypedArray()) { _, i -> valeurLue(lignes[i], "texte") }
                .setNegativeButton("Annuler") { _, _ -> majStatut() }
                .show()
        }
    }

    // ---------- Photos ----------

    private fun prendrePhoto() {
        val c = capture ?: return
        if (photoEnCours) return
        photoEnCours = true
        val idCible = photoPourId
        val dest = if (idCible != null) store.photo(idCible) else store.photoEnAttente
        val tmp = File(dest.parentFile, "tmp_${System.currentTimeMillis()}.jpg")
        b.statut.text = "Photo…"
        c.takePicture(
            ImageCapture.OutputFileOptions.Builder(tmp).build(),
            ContextCompat.getMainExecutor(this),
            object : ImageCapture.OnImageSavedCallback {
                override fun onImageSaved(r: ImageCapture.OutputFileResults) {
                    photoEnCours = false
                    dest.delete(); tmp.renameTo(dest)
                    signaler()
                    fermerCamera(redonnerFocus = idCible == null)
                    if (idCible != null) {
                        store.photoModifiee(idCible)
                        Toast.makeText(this@MainActivity, "Photo ajoutée à la saisie", Toast.LENGTH_SHORT).show()
                        lancerSynchro()
                        afficherListe(true)
                    } else {
                        Toast.makeText(this@MainActivity, "Photo prise ✓", Toast.LENGTH_SHORT).show()
                    }
                }
                override fun onError(e: ImageCaptureException) {
                    photoEnCours = false
                    tmp.delete()
                    Toast.makeText(this@MainActivity, "Photo impossible : ${e.message}", Toast.LENGTH_LONG).show()
                    majStatut()
                }
            }
        )
    }

    /** Charge une photo réduite, dans le bon sens (les photos sont tournées via EXIF). */
    private fun vignette(f: File, largeurMax: Int): Bitmap? {
        return try {
            val o = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeFile(f.path, o)
            var ech = 1
            while (o.outWidth / (ech * 2) >= largeurMax || o.outHeight / (ech * 2) >= largeurMax) ech *= 2
            val bmp = BitmapFactory.decodeFile(f.path, BitmapFactory.Options().apply { inSampleSize = ech }) ?: return null
            val angle = when (ExifInterface(f.path).getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL)) {
                ExifInterface.ORIENTATION_ROTATE_90 -> 90f
                ExifInterface.ORIENTATION_ROTATE_180 -> 180f
                ExifInterface.ORIENTATION_ROTATE_270 -> 270f
                else -> 0f
            }
            if (angle == 0f) bmp
            else Bitmap.createBitmap(bmp, 0, 0, bmp.width, bmp.height, Matrix().apply { postRotate(angle) }, true)
        } catch (e: Exception) { null }
    }

    // ---------- Validation ----------

    private fun changerQuantite(delta: Int) {
        val q = (b.quantite.text?.toString()?.toIntOrNull() ?: 0) + delta
        b.quantite.setText(maxOf(0, q).toString())
        b.quantite.setSelection(b.quantite.text?.length ?: 0)
    }

    /** choix : 0 = demander si l'article est déjà compté ici, 1 = ajouter, 2 = remplacer l'ancien comptage */
    private fun valider(choix: Int = 0) {
        val q = b.quantite.text?.toString()?.toIntOrNull()
        if (q == null) { Toast.makeText(this, "Quantité invalide", Toast.LENGTH_SHORT).show(); return }
        if (refCourante.isEmpty()) { allerEtape(2); return }
        val palette = uniteCourante == Entree.PALETTE
        val gros = uniteCourante == Entree.GROS
        val piece = uniteCourante == Entree.PIECE
        fun demander(champ: EditText, message: String) {
            Toast.makeText(this, message, Toast.LENGTH_LONG).show()
            champ.requestFocus()
            getSystemService(InputMethodManager::class.java)?.showSoftInput(champ, InputMethodManager.SHOW_IMPLICIT)
        }
        val pg = if (gros || palette) b.cartonsParGros.text?.toString()?.toIntOrNull() ?: 0 else 0
        val pp = if (palette) b.parPalette.text?.toString()?.toIntOrNull() ?: 0 else 0
        val pc = if (piece) 0 else b.parCarton.text?.toString()?.toIntOrNull() ?: 0
        if (gros && pg <= 0) { demander(b.cartonsParGros, "Indiquez combien de cartons contient un gros carton"); return }
        if (palette && pp <= 0) { demander(b.parPalette, "Indiquez combien de colis contient une palette"); return }
        if (!piece && pc <= 0) { demander(b.parCarton, "Indiquez combien de pièces contient un carton"); return }
        val prix = lirePrix(b.prix.text?.toString())
        if (prix == null) { demander(b.prix, "Prix invalide (exemple : 2,50)"); return }
        if (!piece) store.memoriserConditionnement(refCourante, pc, if (gros || (palette && pg > 0)) pg else null,
            if (palette) pp else null) // retenu pour la suite
        store.memoriserFiche(refCourante, catArticle, prix) // catégorie et prix retenus pour l'article
        val sp = if (piece) b.sousPieces.text?.toString()?.toIntOrNull() else null

        // Article déjà compté à cet emplacement : on demande s'il faut ajouter ou remplacer
        val anciennes = if (recomptageEnCours != null) emptyList()
            else entrees.filter { it.reference.equals(refCourante, true) && it.emplacement.equals(emplCourant, true) }
        if (choix == 0 && anciennes.isNotEmpty()) {
            val nouvelles = when (uniteCourante) {
                Entree.PALETTE -> q * pp * (if (pg > 0) pg else 1) * pc
                Entree.GROS -> q * pg * pc
                Entree.CARTON -> q * pc
                else -> q
            }
            AlertDialog.Builder(this)
                .setTitle("$refCourante déjà compté ici")
                .setMessage("À « ${emplCourant.ifEmpty { "sans emplacement" }} », il y a déjà ${anciennes.sumOf { it.pieces() }} pcs " +
                    "(${anciennes.size} saisie${if (anciennes.size > 1) "s" else ""}).\n\n" +
                    "Les $nouvelles pcs que vous venez de compter :")
                .setPositiveButton("REMPLACENT l'ancien comptage") { _, _ -> valider(2) }
                .setNegativeButton("S'AJOUTENT (pièces en plus)") { _, _ -> valider(1) }
                .setNeutralButton("Annuler", null)
                .show()
            return
        }
        if (choix == 2) anciennes.forEach { store.supprimer(it.id) } // le nouveau comptage remplace les anciens

        val nouvelle = Entree(
            InventaireStore.maintenant(), refCourante, q, sourceRef,
            emplacement = emplCourant, unite = uniteCourante, parCarton = pc, sousPieces = sp, cartonsParGros = pg,
            categorie = catArticle, prix = prix, parPalette = pp,
            recomptage = recomptageEnCours?.id ?: if (choix == 2) Entree.REMPLACE else 0
        )
        store.ajouter(nouvelle)
        val recompte = recomptageEnCours
        if (recompte != null) store.marquerRecomptageFait(recompte.id)
        store.attacherPhotoEnAttente(nouvelle.id)
        if (emplCourant.isNotEmpty()) {
            dernierEmplacement = emplCourant
            prefs.edit().putString(CLE_DERNIER_EMPL, emplCourant).apply()
        }
        Toast.makeText(
            this,
            "✔ ${nouvelle.reference} : ${nouvelle.libelleQuantite()}" + if (prix > 0) " — ${euros(nouvelle.valeur())}" else "",
            Toast.LENGTH_SHORT
        ).show()

        // On reste dans le même emplacement : article suivant
        refCourante = ""
        sourceRef = "manuel"
        rafraichirListe()
        lancerSynchro()
        allerEtape(2)
        if (recompte != null) { // recomptage fait : retour à l'accueil (liste des autres recomptages)
            afficherPage(Page.ACCUEIL)
            if (store.recomptagesAFaire().isNotEmpty()) choisirRecomptage()
        }
    }

    // ---------- Recomptages demandés par le serveur ----------

    private fun choisirRecomptage() {
        val liste = store.recomptagesAFaire().filter { recomptageIci(it) }
        if (liste.isEmpty()) { rafraichirListe(); return }
        val lignes = liste.map { r ->
            val nom = store.fiche(r.reference)?.nom?.takeIf { it.isNotEmpty() }?.let { " — $it" } ?: ""
            "${r.reference}$nom\n📍 ${r.emplacement.ifEmpty { "sans emplacement" }}" +
                if (r.motif.isNotEmpty()) "\n${r.motif}" else ""
        }.toTypedArray()
        AlertDialog.Builder(this)
            .setTitle("⚠ À recompter (${liste.size})")
            .setItems(lignes) { _, i -> demarrerRecomptage(liste[i]) }
            .setNegativeButton("Plus tard", null)
            .show()
    }

    private fun demarrerRecomptage(r: Recomptage) {
        emplCourant = r.emplacement
        refCourante = r.reference
        sourceRef = "recomptage"
        afficherPage(Page.SCAN)
        recomptageEnCours = r
        allerEtape(3)
    }

    // ---------- Page liste ----------

    private fun afficherListe(ouvrir: Boolean) = afficherPage(if (ouvrir) Page.LISTE else Page.SCAN)

    /** Appui court sur une ligne : corriger l'article, l'emplacement ou la quantité. */
    private fun modifier(position: Int) {
        val e = saisieA(position) ?: return
        val d = resources.displayMetrics.density
        val marge = (16 * d).toInt()

        val champRef = EditText(this).apply {
            setText(e.reference)
            hint = "Référence de l'article"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            maxLines = 1
        }
        val champEmpl = EditText(this).apply {
            setText(e.emplacement)
            hint = "Emplacement"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            maxLines = 1
        }
        val champQte = EditText(this).apply {
            setText(e.quantite.toString())
            inputType = InputType.TYPE_CLASS_NUMBER
            gravity = android.view.Gravity.CENTER
            textSize = 22f
            setSelectAllOnFocus(true)
        }
        fun bouton(texte: String, delta: Int) = MaterialButton(this).apply {
            text = texte
            textSize = 20f
            setOnClickListener {
                val q = (champQte.text.toString().toIntOrNull() ?: 0) + delta
                champQte.setText(maxOf(0, q).toString())
            }
        }
        val ligneQte = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = android.view.Gravity.CENTER_VERTICAL
            addView(bouton("−", -1), LinearLayout.LayoutParams((64 * d).toInt(), LinearLayout.LayoutParams.WRAP_CONTENT))
            addView(champQte, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
            addView(bouton("+", +1), LinearLayout.LayoutParams((64 * d).toInt(), LinearLayout.LayoutParams.WRAP_CONTENT))
        }
        val rbPalette = RadioButton(this).apply { text = "Palette"; id = View.generateViewId(); textSize = 16f }
        val rbGros = RadioButton(this).apply { text = "Gros ctn"; id = View.generateViewId(); textSize = 16f }
        val rbCarton = RadioButton(this).apply { text = "Carton"; id = View.generateViewId(); textSize = 16f }
        val rbPiece = RadioButton(this).apply { text = "Pièce"; id = View.generateViewId(); textSize = 16f }
        val groupe = RadioGroup(this).apply {
            orientation = RadioGroup.HORIZONTAL
            addView(rbPalette); addView(rbGros); addView(rbCarton); addView(rbPiece)
            check(when { e.estPalette -> rbPalette.id; e.estGros -> rbGros.id; e.estCarton -> rbCarton.id; else -> rbPiece.id })
        }
        val champParPalette = EditText(this).apply {
            hint = "Colis par palette (gros cartons, ou cartons)"
            inputType = InputType.TYPE_CLASS_NUMBER
            setText(if (e.estPalette) e.parPalette.toString() else store.parPalette(e.reference)?.toString() ?: "")
        }
        val champParGros = EditText(this).apply {
            hint = "Cartons par gros carton"
            inputType = InputType.TYPE_CLASS_NUMBER
            setText(if (e.estGros || (e.estPalette && e.cartonsParGros > 0)) e.cartonsParGros.toString()
                    else store.cartonsParGros(e.reference)?.toString() ?: "")
        }
        val champParCarton = EditText(this).apply {
            hint = "Pièces par carton"
            inputType = InputType.TYPE_CLASS_NUMBER
            setText(if (!e.estPiece) e.parCarton.toString() else store.parCarton(e.reference)?.toString() ?: "")
        }
        val champSousPieces = EditText(this).apply {
            hint = "Sous-pièces restantes (facultatif)"
            inputType = InputType.TYPE_CLASS_NUMBER
            setText(e.sousPieces?.toString() ?: "")
        }
        fun majChamps() {
            val sel = groupe.checkedRadioButtonId
            champParPalette.visibility = if (sel == rbPalette.id) View.VISIBLE else View.GONE
            champParGros.visibility = if (sel == rbGros.id || sel == rbPalette.id) View.VISIBLE else View.GONE
            champParCarton.visibility = if (sel == rbPiece.id) View.GONE else View.VISIBLE
            champSousPieces.visibility = if (sel == rbPiece.id) View.VISIBLE else View.GONE
        }
        groupe.setOnCheckedChangeListener { _, _ -> majChamps() }
        majChamps()
        val boite = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(marge, marge / 2, marge, 0)
            addView(champRef)
            addView(champEmpl)
            addView(groupe)
            addView(ligneQte)
            addView(champParPalette)
            addView(champParGros)
            addView(champParCarton)
            addView(champSousPieces)
        }
        var catSaisie = e.categorie
        val btnCatSaisie = MaterialButton(this, null, com.google.android.material.R.attr.materialButtonOutlinedStyle)
        fun majBtnCat() { btnCatSaisie.text = "Catégorie : ${catSaisie.ifEmpty { "(aucune)" }}  ▾" }
        majBtnCat()
        btnCatSaisie.setOnClickListener {
            choisirCategorie("Catégorie", avecToutes = false, actuelle = catSaisie) { c -> catSaisie = c.orEmpty(); majBtnCat() }
        }
        val champPrix = EditText(this).apply {
            hint = "Prix par pièce (€)"
            inputType = InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_FLAG_DECIMAL
            keyListener = android.text.method.DigitsKeyListener.getInstance("0123456789.,")
            setText(if (e.prix > 0) prixSaisie(e.prix) else "")
        }
        boite.addView(btnCatSaisie)
        boite.addView(champPrix)
        val fichierPhoto = store.photo(e.id)
        if (fichierPhoto.exists()) {
            vignette(fichierPhoto, 800)?.let { bmp ->
                boite.addView(ImageView(this).apply {
                    setImageBitmap(bmp)
                    adjustViewBounds = true
                    scaleType = ImageView.ScaleType.FIT_CENTER
                }, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, (200 * d).toInt()).apply { topMargin = marge / 2 })
            }
        }
        val btnPhotoSaisie = MaterialButton(this, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = if (fichierPhoto.exists()) "📷 Remplacer la photo" else "📷 Ajouter une photo"
            visibility = if (photoPossible) View.VISIBLE else View.GONE
        }
        boite.addView(btnPhotoSaisie)

        val dialogue = AlertDialog.Builder(this)
            .setTitle("Corriger la saisie")
            .setMessage("Saisie du ${e.date}")
            .setView(ScrollView(this).apply { addView(boite) })
            .setPositiveButton("Enregistrer") { _, _ ->
                val ref = champRef.text.toString().trim()
                val empl = champEmpl.text.toString().trim()
                val q = champQte.text.toString().toIntOrNull()
                val sel = groupe.checkedRadioButtonId
                val unite = when (sel) { rbPalette.id -> Entree.PALETTE; rbGros.id -> Entree.GROS
                    rbCarton.id -> Entree.CARTON; else -> Entree.PIECE }
                val piece = unite == Entree.PIECE
                val pal = unite == Entree.PALETTE
                val pg = if (unite == Entree.GROS || pal) champParGros.text.toString().toIntOrNull() ?: 0 else 0
                val pp = if (pal) champParPalette.text.toString().toIntOrNull() ?: 0 else 0
                val pc = if (piece) 0 else champParCarton.text.toString().toIntOrNull() ?: 0
                val prix = lirePrix(champPrix.text.toString())
                if (ref.isEmpty() || q == null || prix == null || (!piece && pc <= 0) || (unite == Entree.GROS && pg <= 0) ||
                    (pal && pp <= 0)) {
                    Toast.makeText(this, "Référence, quantité, conditionnement ou prix invalide", Toast.LENGTH_LONG).show()
                    return@setPositiveButton
                }
                if (!piece) store.memoriserConditionnement(ref, pc, if (unite == Entree.GROS || (pal && pg > 0)) pg else null,
                    if (pal) pp else null)
                val corrigee = e.copy(
                    reference = ref, emplacement = empl, quantite = q,
                    unite = unite, parCarton = pc, cartonsParGros = pg, parPalette = pp,
                    sousPieces = if (piece) champSousPieces.text.toString().toIntOrNull() else null,
                    categorie = catSaisie, prix = prix
                )
                if (corrigee != e) {
                    // catégorie et prix : fiche de l'article + toutes ses saisies
                    store.memoriserFiche(ref, catSaisie, prix)
                    store.modifier(corrigee)
                    rafraichirListe()
                    lancerSynchro()
                }
            }
            .setNeutralButton("Supprimer") { _, _ -> supprimer(position) }
            .setNegativeButton("Annuler", null)
            .create()
        btnPhotoSaisie.setOnClickListener {
            dialogue.dismiss()
            afficherListe(false)
            photoPourId = e.id
            ouvrirCamera(photo = true)
        }
        dialogue.show()
    }

    /** Saisie à la ligne [position] de la liste (affichée du plus récent au plus ancien). */
    private fun saisieA(position: Int): Entree? = affichees.asReversed().getOrNull(position)

    private fun supprimer(position: Int) {
        val e = saisieA(position) ?: return
        AlertDialog.Builder(this)
            .setTitle("Supprimer cette saisie ?")
            .setMessage("${e.reference} : ${e.libelleQuantite()}" + (if (e.emplacement.isNotEmpty()) "  @ ${e.emplacement}" else "") + "\n${e.date}")
            .setPositiveButton("Supprimer") { _, _ ->
                store.supprimer(e.id)
                rafraichirListe()
                lancerSynchro()
            }
            .setNegativeButton("Annuler", null)
            .show()
    }

    private fun rafraichirListe() {
        entrees = store.lire()
        val cat = categorieActive
        affichees = if (cat == null) entrees else entrees.filter { it.categorie == cat }
        adaptateur.clear()
        val fiches = store.fiches()
        adaptateur.addAll(affichees.asReversed().map {
            it.reference +
                (fiches[it.reference]?.nom?.takeIf { n -> n.isNotEmpty() }?.let { n -> " – ${n.take(30)}" } ?: "") +
                (if (it.emplacement.isNotEmpty()) "  @ ${it.emplacement}" else "") +
                "   ${it.libelleQuantite()}" +
                (if (it.prix > 0) "  = ${euros(it.valeur())}" else "") +
                "   (${it.date.takeLast(8)})" +
                (if (store.aPhoto(it.id)) "  📷" else "") +
                (if (it.recomptage > 0) "  🔢 recomptage" else if (it.recomptage < 0) "  ↻ remplace" else "")
        })
        adaptateur.notifyDataSetChanged()
        majCategorieBouton()
        b.titreListe.text = if (cat == null) "Saisies" else "Saisies — $cat"

        val refs = affichees.map { it.reference }.distinct().size
        val version = packageManager.getPackageInfo(packageName, 0).versionName
        val nonEnvoyees = entrees.count { !it.envoye }
        val ligneSynchro = when {
            synchro.url().isEmpty() -> "Raspberry : recherche sur le Wi-Fi… ($nonEnvoyees en attente)"
            nonEnvoyees == 0 && etatSynchro != "OK" && etatSynchro.isNotEmpty() -> "⚠ $etatSynchro"
            nonEnvoyees == 0 -> "Raspberry : ✓ tout est envoyé"
            etatSynchro.isNotEmpty() && etatSynchro != "OK" -> "Raspberry : ⚠ $nonEnvoyees en attente ($etatSynchro)"
            else -> "Raspberry : $nonEnvoyees en attente d'envoi…"
        }
        val sansPrix = affichees.count { it.prix <= 0 }
        val resume = "${affichees.size} saisies — $refs réf. — ${affichees.sumOf { it.pieces() }} pcs"
        val valeur = "Valeur : ${euros(affichees.sumOf { it.valeur() })}" + if (sansPrix > 0) " ($sansPrix sans prix)" else ""
        b.compteur.text = "v$version — $resume — $valeur — $ligneSynchro"
        b.compteurListe.text = "$resume\n$valeur\n$ligneSynchro"
        b.btnListe.text = "Liste (${affichees.size})"
        b.accueilInfo.text = "${entrees.size} saisie(s) en cours\n${if (siteCourant == null) "${store.emplacements().size} emplacement(s)" else "${store.emplacements().count { duSite(it) }} emplacement(s) ici"} · " +
            "${store.fiches().size} article(s) connu(s)"
        val tousRc = store.recomptagesAFaire()
        val aRecompter = tousRc.count { recomptageIci(it) }
        val ailleurs = tousRc.size - aRecompter
        if (ailleurs > 0 && siteCourant != null) b.accueilInfo.append("\n⚠ $ailleurs autre(s) à recompter au " +
            (if (siteCourant == "magasin") "dépôt" else "magasin"))
        // rien avant d'avoir choisi le lieu (magasin / dépôt)
        b.btnAccueilRecomptages.visibility = if (aRecompter > 0 && siteCourant != null) View.VISIBLE else View.GONE
        b.btnAccueilRecomptages.text = "⚠   À recompter ($aRecompter)"
        b.accueilVersion.text = "v$version — $ligneSynchro"
    }

    // ---------- Export ----------

    private fun partager() {
        if (affichees.isEmpty()) { Toast.makeText(this, "Inventaire vide", Toast.LENGTH_SHORT).show(); return }
        val fichiers = store.exporter(categorieActive)
        val uris = ArrayList<Uri>(fichiers.map { FileProvider.getUriForFile(this, "$packageName.fileprovider", it) })
        val intent = Intent(Intent.ACTION_SEND_MULTIPLE).apply {
            type = if (fichiers.any { it.extension == "zip" }) "*/*" else "text/csv"
            putParcelableArrayListExtra(Intent.EXTRA_STREAM, uris)
            putExtra(
                Intent.EXTRA_SUBJECT,
                "Inventaire ${categorieActive?.let { "$it " } ?: ""}${InventaireStore.maintenant()}"
            )
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        startActivity(Intent.createChooser(intent, "Envoyer l'inventaire"))
    }

    private fun nouvelInventaire() {
        AlertDialog.Builder(this)
            .setTitle("Nouvel inventaire")
            .setMessage("L'inventaire en cours (${entrees.size} saisies) sera archivé dans le téléphone et la liste remise à zéro.\n\nPensez à le partager avant.")
            .setPositiveButton("Archiver et recommencer") { _, _ ->
                store.archiver()
                dernierEmplacement = ""
                emplCourant = ""
                refCourante = ""
                allerEtape(1)
                prefs.edit().remove(CLE_DERNIER_EMPL).apply()
                rafraichirListe()
            }
            .setNegativeButton("Annuler", null)
            .show()
    }

    // ---------- Catégories ----------

    private fun changerCategorieActive(cat: String?) {
        categorieActive = cat
        prefs.edit().putString(CLE_CAT_ACTIVE, cat.orEmpty()).apply()
        rafraichirListe()
        if (etape == 3) {
            if (store.fiche(refCourante)?.categorie.isNullOrEmpty()) { catArticle = cat.orEmpty(); majCatArticle() }
            majRecap()
        }
    }

    /**
     * Choix d'une catégorie dans la liste, avec « + Nouvelle catégorie… ».
     * avecToutes = filtre (« Toutes » → null) ; sinon fiche article (« (aucune) » → "").
     */
    private fun choisirCategorie(titre: String, avecToutes: Boolean, actuelle: String?, retour: (String?) -> Unit) {
        val cats = store.categories()
        val premier = if (avecToutes) "Toutes les catégories" else "(aucune)"
        val items = listOf(premier) + cats + "+ Nouvelle catégorie…"
        val coche = when {
            actuelle.isNullOrEmpty() -> 0
            else -> cats.indexOf(actuelle).let { if (it >= 0) it + 1 else -1 }
        }
        AlertDialog.Builder(this)
            .setTitle(titre)
            .setSingleChoiceItems(items.toTypedArray(), coche) { d, i ->
                d.dismiss()
                when (i) {
                    0 -> retour(if (avecToutes) null else "")
                    items.size - 1 -> nouvelleCategorie { retour(it) }
                    else -> retour(cats[i - 1])
                }
            }
            .setNegativeButton("Annuler", null)
            .show()
    }

    private fun nouvelleCategorie(retour: (String) -> Unit) {
        val champ = EditText(this).apply {
            hint = "Nom de la catégorie"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
            maxLines = 1
        }
        val marge = (16 * resources.displayMetrics.density).toInt()
        AlertDialog.Builder(this)
            .setTitle("Nouvelle catégorie")
            .setView(LinearLayout(this).apply { setPadding(marge, marge / 2, marge, 0); addView(champ) })
            .setPositiveButton("Créer") { _, _ ->
                val nom = champ.text.toString().trim()
                if (nom.isNotEmpty()) { store.ajouterCategorie(nom); retour(nom) }
            }
            .setNegativeButton("Annuler", null)
            .show()
        champ.requestFocus()
    }

    /** Liste des catégories : créer, renommer, supprimer. */
    private fun gererCategories() {
        val cats = store.categories()
        val nb = store.articlesParCategorie()
        val items = cats.map { "$it   (${nb[it] ?: 0} article${if ((nb[it] ?: 0) > 1) "s" else ""})" }
        val builder = AlertDialog.Builder(this)
            .setTitle("Catégories")
            .setPositiveButton("+ Ajouter") { _, _ -> nouvelleCategorie { gererCategories() } }
            .setNegativeButton("Fermer", null)
        if (cats.isEmpty()) builder.setMessage("Aucune catégorie pour l'instant.\nAjoutez-en une, ou choisissez-la à l'étape Quantité.")
        else builder.setItems(items.toTypedArray()) { _, i -> actionCategorie(cats[i]) }
        builder.show()
    }

    private fun actionCategorie(cat: String) {
        AlertDialog.Builder(this)
            .setTitle(cat)
            .setItems(arrayOf("Renommer", "Supprimer")) { _, choix ->
                if (choix == 0) {
                    val champ = EditText(this).apply { setText(cat); maxLines = 1; selectAll() }
                    val marge = (16 * resources.displayMetrics.density).toInt()
                    AlertDialog.Builder(this)
                        .setTitle("Renommer « $cat »")
                        .setView(LinearLayout(this).apply { setPadding(marge, marge / 2, marge, 0); addView(champ) })
                        .setPositiveButton("Renommer") { _, _ ->
                            val nom = champ.text.toString().trim()
                            if (nom.isNotEmpty() && nom != cat) {
                                store.renommerCategorie(cat, nom)
                                if (categorieActive == cat) changerCategorieActive(nom) else rafraichirListe()
                                lancerSynchro()
                            }
                            gererCategories()
                        }
                        .setNegativeButton("Annuler") { _, _ -> gererCategories() }
                        .show()
                } else {
                    AlertDialog.Builder(this)
                        .setTitle("Supprimer « $cat » ?")
                        .setMessage("Les articles de cette catégorie deviendront « sans catégorie ». Les saisies ne sont pas supprimées.")
                        .setPositiveButton("Supprimer") { _, _ ->
                            store.renommerCategorie(cat, "")
                            if (categorieActive == cat) changerCategorieActive(null) else rafraichirListe()
                            lancerSynchro()
                            gererCategories()
                        }
                        .setNegativeButton("Annuler") { _, _ -> gererCategories() }
                        .show()
                }
            }
            .setNegativeButton("Retour") { _, _ -> gererCategories() }
            .show()
    }

    /** Articles connus de la catégorie active qui n'ont pas encore été comptés dans cet inventaire. */
    private fun afficherNonComptes() {
        val refs = store.nonComptes(categorieActive)
        val ou = categorieActive?.let { "de « $it » " } ?: ""
        if (refs.isEmpty()) {
            AlertDialog.Builder(this)
                .setTitle("Pas encore comptés")
                .setMessage(
                    "Tous les articles connus ${ou}ont été comptés ✓\n\n" +
                        "(L'appli connaît les articles déjà saisis au moins une fois, dans cet inventaire ou un précédent.)"
                )
                .setPositiveButton("OK", null)
                .show()
            return
        }
        AlertDialog.Builder(this)
            .setTitle("Pas encore comptés ${ou}(${refs.size})")
            .setItems(refs.map { r -> store.nom(r).let { n -> if (n.isEmpty()) r else "$r – $n" } }.toTypedArray()) { _, i ->
                // Compter cet article tout de suite (dans l'emplacement en cours)
                afficherListe(false)
                refCourante = refs[i]
                sourceRef = "manuel"
                allerEtape(2)
            }
            .setNegativeButton("Fermer", null)
            .show()
    }

    // ---------- Raspberry ----------

    private fun lancerSynchro(manuel: Boolean = false) {
        if (synchroEnCours) {
            if (manuel) Toast.makeText(this, "Synchronisation déjà en cours…", Toast.LENGTH_SHORT).show()
            return
        }
        synchroEnCours = true
        if (manuel) {
            b.btnAccueilSynchro.isEnabled = false
            b.btnAccueilSynchro.text = "⏳   Synchronisation…"
        }
        synchroExecutor.execute {
            val r = synchro.envoyer()
            runOnUiThread {
                synchroEnCours = false
                etatSynchro = r.message
                b.btnAccueilSynchro.isEnabled = true
                b.btnAccueilSynchro.text = "🔄   Synchroniser maintenant"
                if (manuel) Toast.makeText(this,
                    if (r.ok) "✔ Synchronisé avec le Raspberry (saisies envoyées, articles et emplacements à jour)"
                    else "✖ ${r.message}", Toast.LENGTH_LONG).show()
                if (synchro.saisiesArchivees > 0) {
                    Toast.makeText(this, "Le serveur a démarré un nouvel inventaire : ${synchro.saisiesArchivees} " +
                        "ancienne(s) saisie(s) retirée(s) de la liste (gardées dans les archives)", Toast.LENGTH_LONG).show()
                    synchro.saisiesArchivees = 0
                }
                // la liste d'emplacements ou un renommage a pu venir du serveur
                dernierEmplacement = prefs.getString(CLE_DERNIER_EMPL, "").orEmpty()
                if (page == Page.EMPLACEMENTS) rafraichirEmplacements()
                if (page == Page.SCAN && etape == 1 && !b.champ.isPopupShowing) suggestions.remplacer(emplacementsConnus())
                rafraichirListe()
            }
        }
    }

    override fun onResume() {
        super.onResume()
        decouverte.demarrer()
        minuterie.post(synchroPeriodique)
    }

    override fun onPause() {
        super.onPause()
        minuterie.removeCallbacks(synchroPeriodique)
        decouverte.arreter()
    }

    private fun adresseComplete(saisie: String): String = Synchro.completerAdresse(saisie)

    private fun reglages() {
        val marge = (16 * resources.displayMetrics.density).toInt()
        fun titre(t: String) = TextView(this).apply {
            text = t; textSize = 13f; setPadding(0, marge, 0, 0); setTypeface(typeface, android.graphics.Typeface.BOLD)
        }
        val champUrl = EditText(this).apply {
            hint = "ex. 192.168.1.197 ou inventaire.local"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine()
            setText(prefs.getString(Synchro.CLE_URL, ""))
        }
        val champNom = EditText(this).apply {
            hint = "ex. Crosscall 1"
            setSingleLine()
            setText(prefs.getString(Synchro.CLE_APPAREIL, ""))
        }
        val resultat = TextView(this).apply { textSize = 15f; setPadding(0, marge / 2, 0, 0) }
        val boite = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(marge, 0, marge, 0)
            addView(titre("Adresse à distance (ex. 10.66.0.2 par le tunnel). Sur le Wi-Fi du dépôt, " +
                "le Raspberry est trouvé tout seul ; cette adresse sert ailleurs. Vide = Wi-Fi seulement."))
            addView(champUrl)
            addView(titre("Nom de ce téléphone"))
            addView(champNom)
            addView(resultat)
        }
        val dialogue = AlertDialog.Builder(this)
            .setTitle("Réglages Raspberry")
            .setMessage(
                (if (decouverte.adresse != null) "Trouvé sur le Wi-Fi : ${decouverte.nom}\n(${decouverte.adresse})"
                 else "Aucun Raspberry trouvé sur le Wi-Fi pour l'instant.") +
                    "\nAdresse utilisée : ${synchro.url().ifEmpty { "aucune" }}"
            )
            .setView(boite)
            .setPositiveButton("Enregistrer") { _, _ ->
                val url = adresseComplete(champUrl.text.toString())
                prefs.edit()
                    .putString(Synchro.CLE_URL, url)
                    .putString(Synchro.CLE_APPAREIL, champNom.text.toString().trim())
                    .apply()
                etatSynchro = ""
                lancerSynchro(manuel = true)
            }
            .setNeutralButton("Tester", null)
            .setNegativeButton("Annuler", null)
            .create()
        dialogue.setOnShowListener {
            // « Tester » ne ferme pas la fenêtre : on essaie l'adresse tapée (ou celle trouvée sur le Wi-Fi)
            dialogue.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener {
                val url = adresseComplete(champUrl.text.toString()).ifEmpty { decouverte.adresse.orEmpty() }
                if (url.isEmpty()) { resultat.text = "Tapez une adresse (aucun Raspberry trouvé automatiquement)."; return@setOnClickListener }
                resultat.text = "⏳ Test de $url…"
                Thread {
                    val texte = try {
                        val c = java.net.URL("$url/api/ping").openConnection() as java.net.HttpURLConnection
                        c.connectTimeout = 4000; c.readTimeout = 4000
                        try {
                            if (c.responseCode == 200) {
                                val j = org.json.JSONObject(c.inputStream.bufferedReader().readText())
                                "✔ Raspberry trouvé : « ${j.optString("inventaire")} »"
                            } else "✖ Le serveur répond avec l'erreur ${c.responseCode}"
                        } finally { c.disconnect() }
                    } catch (e: java.net.ConnectException) {
                        "✖ $url refuse la connexion : l'appareil existe mais le serveur d'inventaire n'y tourne pas"
                    } catch (e: java.net.SocketTimeoutException) {
                        "✖ Pas de réponse de $url (mauvaise adresse, ou autre Wi-Fi ?)"
                    } catch (e: java.net.UnknownHostException) {
                        "✖ Nom inconnu sur ce réseau : essayez l'adresse IP"
                    } catch (e: Exception) {
                        "✖ ${e.javaClass.simpleName} ${e.message.orEmpty().take(60)}"
                    }
                    runOnUiThread { resultat.text = texte }
                }.start()
            }
        }
        dialogue.show()
    }

    // ---------- Divers ----------

    private fun majStatut() {
        val scan = cameraOuverte && !cameraPourPhoto
        b.btnLire.visibility = if (scan && modeTexte) View.VISIBLE else View.GONE
        b.viseur.visibility = if (scan && !modeTexte) View.VISIBLE else View.GONE
        b.btnCapture.visibility = if (cameraOuverte && cameraPourPhoto) View.VISIBLE else View.GONE
        b.btnPhoto.visibility = if (photoPossible) View.VISIBLE else View.GONE
        b.btnPhoto.text = if (store.photoEnAttente.exists()) "📷 Photo prise ✓ (refaire)" else "📷 Ajouter une photo"
        b.statut.text = when {
            cameraPourPhoto && photoPourId != null -> "Cadrez le produit (photo pour la saisie choisie)"
            cameraPourPhoto -> "Cadrez le produit"
            etape == 1 && modeTexte -> "Cadrez l'étiquette d'emplacement puis LIRE"
            etape == 1 -> "Visez le code-barres de l'emplacement"
            modeTexte -> "Cadrez la référence de l'article puis LIRE"
            else -> "Visez le code-barres de l'article"
        }
    }

    private fun signaler() {
        bip?.startTone(ToneGenerator.TONE_PROP_BEEP, 120)
        val vibreur: Vibrator? = if (Build.VERSION.SDK_INT >= 31)
            getSystemService(VibratorManager::class.java)?.defaultVibrator
        else @Suppress("DEPRECATION") getSystemService(VIBRATOR_SERVICE) as? Vibrator
        vibreur?.vibrate(VibrationEffect.createOneShot(80, VibrationEffect.DEFAULT_AMPLITUDE))
    }

    private fun cacherClavier() {
        getSystemService(InputMethodManager::class.java)?.hideSoftInputFromWindow(b.root.windowToken, 0)
    }

    override fun onDestroy() {
        super.onDestroy()
        cameraExecutor.shutdown()
        lecteurCodes.close()
        lecteurTexte.close()
        bip?.release()
        synchroExecutor.shutdown()
    }

    companion object {
        private const val CLE_DERNIER_EMPL = "dernier_emplacement"
        private const val CLE_MODE_ARTICLE = "mode_texte_article"
        private const val CLE_MODE_EMPL = "mode_texte_emplacement_v2"
        private const val CLE_UNITE = "unite"
        private const val CLE_CAT_ACTIVE = "categorie_active"
        private const val CLE_SITE = "site_inventaire"
    }
}

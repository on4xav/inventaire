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
    private var dernierEmplacement = ""
    private var modeTexteArticle = false
    private var modeTexteEmplacement = false
    private var uniteCourante = Entree.PIECE

    // Etat partagé avec le fil d'analyse caméra
    @Volatile private var modeTexte = false
    @Volatile private var enPause = false          // pas de lecture (étape 3, liste ouverte…)
    @Volatile private var demandeLecture = false   // mode texte : lire la prochaine image
    @Volatile private var ignorerAvant = 0L        // petit délai après un changement d'étape
    @Volatile private var listeOuverte = false

    private val demandePermission =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { ok ->
            if (ok) demarrerCamera()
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
        uniteCourante = if (prefs.getString(CLE_UNITE, Entree.PIECE) == Entree.CARTON) Entree.CARTON else Entree.PIECE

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
        b.btnPhoto.setOnClickListener { prendrePhoto() }
        b.preview.setOnClickListener { if (etape < 3) declencherLecture() }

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
        b.groupeUnite.addOnButtonCheckedListener { _, id, coche ->
            if (!coche) return@addOnButtonCheckedListener
            uniteCourante = if (id == b.btnUniteCarton.id) Entree.CARTON else Entree.PIECE
            prefs.edit().putString(CLE_UNITE, uniteCourante).apply()
            majUnite()
        }
        b.btnRetour.setOnClickListener { if (etape > 1) allerEtape(etape - 1) }
        b.btnSuivant.setOnClickListener { suivant() }
        b.btnListe.setOnClickListener { afficherListe(true) }
        b.compteur.setOnClickListener { lancerSynchro() }

        // --- page liste
        b.btnFermerListe.setOnClickListener { afficherListe(false) }
        b.liste.setOnItemClickListener { _, _, position, _ -> modifier(position) }
        b.liste.setOnItemLongClickListener { _, _, position, _ -> supprimer(position); true }
        b.btnPartager.setOnClickListener { partager() }
        b.btnNouveau.setOnClickListener { nouvelInventaire() }
        b.btnReglages.setOnClickListener { reglages() }
        b.compteurListe.setOnClickListener { lancerSynchro() }

        // Bouton « retour » d'Android : liste → scan, puis étape précédente
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                when {
                    listeOuverte -> afficherListe(false)
                    etape > 1 -> allerEtape(etape - 1)
                    else -> { isEnabled = false; onBackPressedDispatcher.onBackPressed() }
                }
            }
        })

        rafraichirListe()
        allerEtape(1)
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED)
            demarrerCamera()
        else demandePermission.launch(Manifest.permission.CAMERA)
    }

    // ---------- Etapes ----------

    private fun allerEtape(n: Int) {
        etape = n
        demandeLecture = false
        ignorerAvant = SystemClock.elapsedRealtime() + 900 // évite de relire le code de l'étape précédente

        when (n) {
            1 -> {
                b.titreEtape.text = "① Emplacement"
                b.champLayout.hint = "Emplacement (rayon, étagère…)"
                b.champ.setText(emplCourant)
                modeTexte = modeTexteEmplacement
            }
            2 -> {
                b.titreEtape.text = "② Article"
                b.champLayout.hint = "Référence de l'article"
                b.champ.setText(refCourante)
                modeTexte = modeTexteArticle
            }
            3 -> {
                b.titreEtape.text = "③ Quantité"
                b.quantite.setText("1")
                b.parCarton.setText(store.parCarton(refCourante)?.toString() ?: "")
                b.sousPieces.setText("")
                b.groupeUnite.check(if (uniteCourante == Entree.CARTON) b.btnUniteCarton.id else b.btnUnitePiece.id)
                majUnite()
                majRecap()
            }
        }
        if (n < 3) b.groupeMode.check(if (modeTexte) b.btnModeTexte.id else b.btnModeCode.id)
        enPause = (n == 3)

        val scan = if (n < 3) View.VISIBLE else View.GONE
        b.groupeMode.visibility = scan
        b.zoneChamp.visibility = scan
        b.zoneQuantite.visibility = if (n == 3) View.VISIBLE else View.GONE
        b.btnMemeEmplacement.visibility =
            if (n == 1 && dernierEmplacement.isNotEmpty()) View.VISIBLE else View.GONE
        b.btnMemeEmplacement.text = "↺ Reprendre : $dernierEmplacement"
        b.btnRetour.visibility = if (n == 1) View.GONE else View.VISIBLE
        b.btnRetour.text = if (n == 2) "‹ Emplacement" else "‹ Article"
        b.btnSuivant.text = if (n == 3) "✔ VALIDER" else "Suivant ›"

        majEtapes()
        majStatut()

        if (n == 3) {
            b.quantite.requestFocus()
            b.quantite.selectAll()
            b.quantite.postDelayed({
                getSystemService(InputMethodManager::class.java)?.showSoftInput(b.quantite, InputMethodManager.SHOW_IMPLICIT)
            }, 150)
        } else {
            b.champ.clearFocus()
            cacherClavier()
        }
    }

    private fun suivant() {
        when (etape) {
            1 -> {
                emplCourant = b.champ.text?.toString()?.trim().orEmpty() // vide = sans emplacement
                allerEtape(2)
            }
            2 -> {
                val v = b.champ.text?.toString()?.trim().orEmpty()
                if (v.isEmpty()) {
                    Toast.makeText(this, "Scannez ou tapez la référence de l'article", Toast.LENGTH_SHORT).show()
                    return
                }
                if (v != refCourante) sourceRef = "manuel"
                refCourante = v
                allerEtape(3)
            }
            3 -> valider()
        }
    }

    /** Une valeur vient d'être lue par la caméra (code-barres ou texte). */
    private fun valeurLue(valeur: String, source: String) {
        signaler()
        when (etape) {
            1 -> { emplCourant = valeur; allerEtape(2) }
            2 -> { refCourante = valeur; sourceRef = source; allerEtape(3) }
        }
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
            v.text = if (num < etape) "✓ $libelle\n$valeur" else "${"①②③"[num - 1]} $libelle"
        }
        pave(b.etape1, 1, "Emplacement", emplCourant.ifEmpty { "(aucun)" })
        pave(b.etape2, 2, "Article", refCourante)
        pave(b.etape3, 3, "Quantité", "")
    }

    private fun majUnite() {
        val carton = uniteCourante == Entree.CARTON
        b.zoneParCarton.visibility = if (carton) View.VISIBLE else View.GONE
        b.zoneSousPieces.visibility = if (carton) View.GONE else View.VISIBLE
        majEquivalent()
    }

    private fun majEquivalent() {
        if (uniteCourante != Entree.CARTON) { b.equivalent.text = ""; return }
        val q = b.quantite.text?.toString()?.toIntOrNull() ?: 0
        val pc = b.parCarton.text?.toString()?.toIntOrNull() ?: 0
        b.equivalent.text = if (pc > 0) "= ${q * pc} pièces" else "Combien de pièces dans un carton ?"
        b.equivalent.setTextColor(Color.parseColor(if (pc > 0) "#2E7D32" else "#E07A1F"))
    }

    private fun majRecap() {
        val tout = entrees.filter { it.reference == refCourante }
        val ici = tout.filter { it.emplacement == emplCourant }
        val sb = StringBuilder()
        sb.append("Emplacement : <b>${if (emplCourant.isEmpty()) "(aucun)" else html(emplCourant)}</b><br>")
        sb.append("Article : <b>${html(refCourante)}</b>")
        if (tout.isNotEmpty()) {
            sb.append("<br><font color='#E07A1F'>Déjà compté : ${resumePieces(tout)}")
            if (ici.isNotEmpty() && ici.size < tout.size) sb.append("<br>dont ici : ${resumePieces(ici)}")
            sb.append("</font>")
        }
        b.recap.text = HtmlCompat.fromHtml(sb.toString(), HtmlCompat.FROM_HTML_MODE_LEGACY)
    }

    private fun html(s: String) = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    // ---------- Caméra ----------

    private fun demarrerCamera() {
        val futur = ProcessCameraProvider.getInstance(this)
        futur.addListener({
            val fournisseur = futur.get()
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
                    b.btnPhoto.visibility = View.GONE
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
        if (media == null || enPause || listeOuverte || SystemClock.elapsedRealtime() < ignorerAvant ||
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
        if (etape == 3) return
        if (modeTexte) {
            b.statut.text = "Lecture du texte…"
            ignorerAvant = 0
            demandeLecture = true
        } else {
            enPause = false
            majStatut()
        }
    }

    /** Touches volume : gâchette aux étapes 1-2, quantité + / − à l'étape 3 (pratique avec des gants). */
    override fun onKeyDown(keyCode: Int, event: KeyEvent?): Boolean {
        if (!listeOuverte && (keyCode == KeyEvent.KEYCODE_VOLUME_DOWN || keyCode == KeyEvent.KEYCODE_VOLUME_UP)) {
            if (etape == 3) changerQuantite(if (keyCode == KeyEvent.KEYCODE_VOLUME_UP) +1 else -1)
            else declencherLecture()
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
                    if (idCible != null) {
                        store.photoModifiee(idCible)
                        photoPourId = null
                        Toast.makeText(this@MainActivity, "Photo ajoutée à la saisie", Toast.LENGTH_SHORT).show()
                        rafraichirListe()
                        lancerSynchro()
                    }
                    majStatut()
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

    private fun valider() {
        val q = b.quantite.text?.toString()?.toIntOrNull()
        if (q == null) { Toast.makeText(this, "Quantité invalide", Toast.LENGTH_SHORT).show(); return }
        if (refCourante.isEmpty()) { allerEtape(2); return }
        val carton = uniteCourante == Entree.CARTON
        var pc = 0
        if (carton) {
            pc = b.parCarton.text?.toString()?.toIntOrNull() ?: 0
            if (pc <= 0) {
                Toast.makeText(this, "Indiquez combien de pièces contient un carton", Toast.LENGTH_LONG).show()
                b.parCarton.requestFocus()
                getSystemService(InputMethodManager::class.java)?.showSoftInput(b.parCarton, InputMethodManager.SHOW_IMPLICIT)
                return
            }
            store.memoriserParCarton(refCourante, pc) // retenu pour les prochaines fois
        }
        val sp = if (carton) null else b.sousPieces.text?.toString()?.toIntOrNull()

        val nouvelle = Entree(
            InventaireStore.maintenant(), refCourante, q, sourceRef,
            emplacement = emplCourant, unite = uniteCourante, parCarton = pc, sousPieces = sp
        )
        store.ajouter(nouvelle)
        store.attacherPhotoEnAttente(nouvelle.id)
        if (emplCourant.isNotEmpty()) {
            dernierEmplacement = emplCourant
            prefs.edit().putString(CLE_DERNIER_EMPL, emplCourant).apply()
        }
        Toast.makeText(this, "✔ ${nouvelle.reference} : ${nouvelle.libelleQuantite()}", Toast.LENGTH_SHORT).show()

        // On reste dans le même emplacement : article suivant
        refCourante = ""
        sourceRef = "manuel"
        rafraichirListe()
        lancerSynchro()
        allerEtape(2)
    }

    // ---------- Page liste ----------

    private fun afficherListe(ouvrir: Boolean) {
        listeOuverte = ouvrir
        cacherClavier()
        b.pageListe.visibility = if (ouvrir) View.VISIBLE else View.GONE
        b.pageScan.visibility = if (ouvrir) View.GONE else View.VISIBLE
        if (ouvrir) rafraichirListe()
        else {
            ignorerAvant = SystemClock.elapsedRealtime() + 900
            majStatut()
        }
    }

    /** Appui court sur une ligne : corriger l'article, l'emplacement ou la quantité. */
    private fun modifier(position: Int) {
        val index = entrees.size - 1 - position
        if (index !in entrees.indices) return
        val e = entrees[index]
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
        val rbCarton = RadioButton(this).apply { text = "📦 Carton"; id = View.generateViewId(); textSize = 17f }
        val rbPiece = RadioButton(this).apply { text = "Pièce"; id = View.generateViewId(); textSize = 17f }
        val groupe = RadioGroup(this).apply {
            orientation = RadioGroup.HORIZONTAL
            addView(rbCarton); addView(rbPiece)
            check(if (e.estCarton) rbCarton.id else rbPiece.id)
        }
        val champParCarton = EditText(this).apply {
            hint = "Pièces par carton"
            inputType = InputType.TYPE_CLASS_NUMBER
            setText(if (e.estCarton) e.parCarton.toString() else store.parCarton(e.reference)?.toString() ?: "")
        }
        val champSousPieces = EditText(this).apply {
            hint = "Sous-pièces restantes (facultatif)"
            inputType = InputType.TYPE_CLASS_NUMBER
            setText(e.sousPieces?.toString() ?: "")
        }
        fun majChamps() {
            val c = groupe.checkedRadioButtonId == rbCarton.id
            champParCarton.visibility = if (c) View.VISIBLE else View.GONE
            champSousPieces.visibility = if (c) View.GONE else View.VISIBLE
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
            addView(champParCarton)
            addView(champSousPieces)
        }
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
            visibility = if (capture != null) View.VISIBLE else View.GONE
        }
        boite.addView(btnPhotoSaisie)

        val dialogue = AlertDialog.Builder(this)
            .setTitle("Corriger la saisie")
            .setMessage("Saisie du ${e.date}")
            .setView(boite)
            .setPositiveButton("Enregistrer") { _, _ ->
                val ref = champRef.text.toString().trim()
                val empl = champEmpl.text.toString().trim()
                val q = champQte.text.toString().toIntOrNull()
                val carton = groupe.checkedRadioButtonId == rbCarton.id
                val pc = if (carton) champParCarton.text.toString().toIntOrNull() ?: 0 else 0
                if (ref.isEmpty() || q == null || (carton && pc <= 0)) {
                    Toast.makeText(this, "Référence, quantité ou pièces par carton invalide", Toast.LENGTH_LONG).show()
                    return@setPositiveButton
                }
                if (carton) store.memoriserParCarton(ref, pc)
                val corrigee = e.copy(
                    reference = ref, emplacement = empl, quantite = q,
                    unite = if (carton) Entree.CARTON else Entree.PIECE, parCarton = pc,
                    sousPieces = if (carton) null else champSousPieces.text.toString().toIntOrNull()
                )
                if (corrigee != e) {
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
            photoPourId = e.id
            afficherListe(false)
        }
        dialogue.show()
    }

    private fun supprimer(position: Int) {
        val index = entrees.size - 1 - position // liste affichée du plus récent au plus ancien
        if (index !in entrees.indices) return
        val e = entrees[index]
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
        adaptateur.clear()
        adaptateur.addAll(entrees.asReversed().map {
            it.reference +
                (if (it.emplacement.isNotEmpty()) "  @ ${it.emplacement}" else "") +
                "   ${it.libelleQuantite()}   (${it.date.takeLast(8)})" +
                (if (store.aPhoto(it.id)) "  📷" else "")
        })
        adaptateur.notifyDataSetChanged()

        val refs = entrees.map { it.reference }.distinct().size
        val version = packageManager.getPackageInfo(packageName, 0).versionName
        val nonEnvoyees = entrees.count { !it.envoye }
        val ligneSynchro = when {
            synchro.url().isEmpty() -> "Raspberry : recherche sur le Wi-Fi… ($nonEnvoyees en attente)"
            nonEnvoyees == 0 && etatSynchro != "OK" && etatSynchro.isNotEmpty() -> "⚠ $etatSynchro"
            nonEnvoyees == 0 -> "Raspberry : ✓ tout est envoyé"
            etatSynchro.isNotEmpty() && etatSynchro != "OK" -> "Raspberry : ⚠ $nonEnvoyees en attente ($etatSynchro)"
            else -> "Raspberry : $nonEnvoyees en attente d'envoi…"
        }
        val resume = "${entrees.size} saisies — $refs réf. — ${entrees.sumOf { it.pieces() }} pcs"
        b.compteur.text = "v$version — $resume — $ligneSynchro"
        b.compteurListe.text = "$resume\n$ligneSynchro"
        b.btnListe.text = "Liste (${entrees.size})"
    }

    // ---------- Export ----------

    private fun partager() {
        if (entrees.isEmpty()) { Toast.makeText(this, "Inventaire vide", Toast.LENGTH_SHORT).show(); return }
        val fichiers = store.exporter()
        val uris = ArrayList<Uri>(fichiers.map { FileProvider.getUriForFile(this, "$packageName.fileprovider", it) })
        val intent = Intent(Intent.ACTION_SEND_MULTIPLE).apply {
            type = if (fichiers.any { it.extension == "zip" }) "*/*" else "text/csv"
            putParcelableArrayListExtra(Intent.EXTRA_STREAM, uris)
            putExtra(Intent.EXTRA_SUBJECT, "Inventaire ${InventaireStore.maintenant()}")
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

    // ---------- Raspberry ----------

    private fun lancerSynchro() {
        if (synchroEnCours) return
        synchroEnCours = true
        synchroExecutor.execute {
            val r = synchro.envoyer()
            runOnUiThread {
                synchroEnCours = false
                etatSynchro = r.message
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

    private fun reglages() {
        val marge = (16 * resources.displayMetrics.density).toInt()
        val champUrl = EditText(this).apply {
            hint = "vide = automatique"
            inputType = InputType.TYPE_TEXT_VARIATION_URI
            setText(prefs.getString(Synchro.CLE_URL, ""))
        }
        val champNom = EditText(this).apply {
            hint = "Nom de ce téléphone (ex. Crosscall 1)"
            setText(prefs.getString(Synchro.CLE_APPAREIL, ""))
        }
        val boite = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(marge, marge / 2, marge, 0)
            addView(champUrl)
            addView(champNom)
        }
        AlertDialog.Builder(this)
            .setTitle("Réglages Raspberry")
            .setMessage(
                (if (decouverte.adresse != null) "Trouvé sur le Wi-Fi : ${decouverte.nom}\n(${decouverte.adresse})"
                 else "Aucun Raspberry trouvé sur le Wi-Fi pour l'instant.") +
                    "\n\nLaissez l'adresse vide pour la recherche automatique, ou tapez-la pour la forcer."
            )
            .setView(boite)
            .setPositiveButton("Enregistrer") { _, _ ->
                var url = champUrl.text.toString().trim()
                if (url.isNotEmpty() && !url.startsWith("http")) url = "http://$url"
                prefs.edit()
                    .putString(Synchro.CLE_URL, url)
                    .putString(Synchro.CLE_APPAREIL, champNom.text.toString().trim())
                    .apply()
                etatSynchro = ""
                lancerSynchro()
            }
            .setNegativeButton("Annuler", null)
            .show()
    }

    // ---------- Divers ----------

    private fun majStatut() {
        val scan = etape < 3
        b.btnLire.visibility = if (scan && modeTexte) View.VISIBLE else View.GONE
        b.viseur.visibility = if (scan && !modeTexte) View.VISIBLE else View.GONE
        b.btnPhoto.text = if (store.photoEnAttente.exists()) "📷 ✓" else "📷 Photo"
        b.statut.text = when {
            photoPourId != null -> "Visez le produit puis 📷 Photo (pour la saisie choisie)"
            etape == 3 -> "Tapez la quantité (touches volume : + / −)"
            etape == 1 && modeTexte -> "Cadrez l'étiquette d'emplacement puis LIRE"
            etape == 1 -> "Visez l'étiquette de l'emplacement\n(ou tapez-la, ou Suivant si aucune)"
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
    }
}

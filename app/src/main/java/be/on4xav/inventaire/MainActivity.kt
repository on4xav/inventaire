package be.on4xav.inventaire

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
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
import android.text.InputType
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.util.Size
import android.view.KeyEvent
import android.view.View
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.ArrayAdapter
import android.widget.Toast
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
import androidx.exifinterface.media.ExifInterface
import java.io.File
import be.on4xav.inventaire.databinding.ActivityMainBinding
import com.google.mlkit.vision.barcode.BarcodeScanning
import com.google.mlkit.vision.common.InputImage
import com.google.mlkit.vision.text.TextRecognition
import com.google.mlkit.vision.text.latin.TextRecognizerOptions
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    private lateinit var b: ActivityMainBinding
    private lateinit var store: InventaireStore
    private lateinit var adaptateur: ArrayAdapter<String>
    private var entrees = mutableListOf<Entree>()

    private lateinit var cameraExecutor: ExecutorService
    private var camera: Camera? = null
    private var lampeAllumee = false
    private val lecteurCodes = BarcodeScanning.getClient()
    private val lecteurTexte = TextRecognition.getClient(TextRecognizerOptions.DEFAULT_OPTIONS)
    private var bip: ToneGenerator? = null

    // Photos
    private var capture: ImageCapture? = null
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

    // Etat partagé avec le thread d'analyse caméra
    @Volatile private var modeTexte = false
    @Volatile private var enPause = false          // code lu, on attend la validation
    @Volatile private var demandeLecture = false   // mode texte : lire la prochaine image
    private var sourceReference = "manuel"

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
        synchro = Synchro(store, getSharedPreferences("reglages", MODE_PRIVATE), decouverte)
        cameraExecutor = Executors.newSingleThreadExecutor()
        bip = try { ToneGenerator(AudioManager.STREAM_NOTIFICATION, 90) } catch (e: Exception) { null }

        adaptateur = ArrayAdapter(this, android.R.layout.simple_list_item_1, mutableListOf())
        b.liste.adapter = adaptateur
        rafraichirListe()

        b.groupeMode.addOnButtonCheckedListener { _, id, coche ->
            if (!coche) return@addOnButtonCheckedListener
            modeTexte = (id == b.btnModeTexte.id)
            enPause = false
            majStatut()
        }
        b.btnLire.setOnClickListener { declencherLecture() }
        b.btnLampe.setOnClickListener {
            lampeAllumee = !lampeAllumee
            camera?.cameraControl?.enableTorch(lampeAllumee)
        }
        b.preview.setOnClickListener { enPause = false; majStatut() }
        b.btnPhoto.setOnClickListener { prendrePhoto() }

        b.btnMoins.setOnClickListener { changerQuantite(-1) }
        b.btnPlus.setOnClickListener { changerQuantite(+1) }
        b.btnValider.setOnClickListener { valider() }
        b.quantite.setOnEditorActionListener { _, action, _ ->
            if (action == EditorInfo.IME_ACTION_DONE) { valider(); true } else false
        }

        b.liste.setOnItemClickListener { _, _, position, _ -> modifier(position) }
        b.liste.setOnItemLongClickListener { _, _, position, _ ->
            supprimer(position); true
        }
        b.btnPartager.setOnClickListener { partager() }
        b.btnNouveau.setOnClickListener { nouvelInventaire() }
        b.btnReglages.setOnClickListener { reglages() }
        b.compteur.setOnClickListener { lancerSynchro() }

        majStatut()
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED)
            demarrerCamera()
        else demandePermission.launch(Manifest.permission.CAMERA)
    }

    // ---------- Caméra ----------

    private fun demarrerCamera() {
        val futur = ProcessCameraProvider.getInstance(this)
        futur.addListener({
            val fournisseur = futur.get()
            val apercu = Preview.Builder().build().also { it.setSurfaceProvider(b.preview.surfaceProvider) }
            val selecteurResolution = ResolutionSelector.Builder()
                .setResolutionStrategy(
                    ResolutionStrategy(Size(1280, 720), ResolutionStrategy.FALLBACK_RULE_CLOSEST_HIGHER_THEN_LOWER)
                ).build()
            val analyse = ImageAnalysis.Builder()
                .setResolutionSelector(selecteurResolution)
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
        if (media == null || enPause || (modeTexte && !demandeLecture)) {
            proxy.close(); return
        }
        val image = InputImage.fromMediaImage(media, proxy.imageInfo.rotationDegrees)

        if (!modeTexte) {
            lecteurCodes.process(image)
                .addOnSuccessListener { codes ->
                    val valeur = codes.firstOrNull { !it.rawValue.isNullOrBlank() }?.rawValue
                    if (valeur != null && !enPause && !modeTexte) {
                        enPause = true
                        referenceLue(valeur.trim(), "code")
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
                        .filter { it.length >= 3 }
                        .distinct()
                        // les lignes contenant des chiffres (souvent les références) en premier
                        .sortedByDescending { l -> l.any { it.isDigit() } }
                    choisirLigne(lignes)
                }
                .addOnFailureListener { Toast.makeText(this, "Lecture impossible", Toast.LENGTH_SHORT).show() }
                .addOnCompleteListener { proxy.close() }
        }
    }

    private fun declencherLecture() {
        if (modeTexte) {
            b.statut.text = "Lecture du texte…"
            demandeLecture = true
        } else {
            enPause = false
            majStatut()
        }
    }

    /** Les touches volume servent de gâchette (pratique avec des gants). */
    override fun onKeyDown(keyCode: Int, event: KeyEvent?): Boolean {
        if (keyCode == KeyEvent.KEYCODE_VOLUME_DOWN || keyCode == KeyEvent.KEYCODE_VOLUME_UP) {
            declencherLecture(); return true
        }
        return super.onKeyDown(keyCode, event)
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

    private fun choisirLigne(lignes: List<String>) {
        when {
            lignes.isEmpty() -> {
                Toast.makeText(this, "Aucun texte lu, rapprochez-vous", Toast.LENGTH_SHORT).show()
                majStatut()
            }
            lignes.size == 1 -> referenceLue(lignes[0], "texte")
            else -> AlertDialog.Builder(this)
                .setTitle("Quelle est la référence ?")
                .setItems(lignes.toTypedArray()) { _, i -> referenceLue(lignes[i], "texte") }
                .setNegativeButton("Annuler") { _, _ -> majStatut() }
                .show()
        }
    }

    private fun referenceLue(valeur: String, source: String) {
        sourceReference = source
        b.reference.setText(valeur)
        signaler()
        val total = entrees.filter { it.reference == valeur }.sumOf { it.quantite }
        b.statut.text = if (total > 0) "Déjà compté : $total — tapez la quantité" else "Lu ✓ — tapez la quantité"
        b.quantite.requestFocus()
        b.quantite.selectAll()
        val imm = getSystemService(InputMethodManager::class.java)
        imm?.showSoftInput(b.quantite, InputMethodManager.SHOW_IMPLICIT)
    }

    // ---------- Saisie ----------

    private fun changerQuantite(delta: Int) {
        val q = (b.quantite.text?.toString()?.toIntOrNull() ?: 0) + delta
        b.quantite.setText(maxOf(0, q).toString())
    }

    private fun valider() {
        val ref = b.reference.text?.toString()?.trim().orEmpty()
        val q = b.quantite.text?.toString()?.toIntOrNull()
        if (ref.isEmpty()) { Toast.makeText(this, "Pas de référence", Toast.LENGTH_SHORT).show(); return }
        if (q == null) { Toast.makeText(this, "Quantité invalide", Toast.LENGTH_SHORT).show(); return }

        val nouvelle = Entree(InventaireStore.maintenant(), ref, q, sourceReference)
        store.ajouter(nouvelle)
        store.attacherPhotoEnAttente(nouvelle.id)
        rafraichirListe()
        lancerSynchro()

        b.reference.setText("")
        b.quantite.setText("1")
        sourceReference = "manuel"
        cacherClavier()
        b.reference.clearFocus(); b.quantite.clearFocus()
        enPause = false
        majStatut()
    }

    /** Appui court sur une ligne : corriger la quantité ou la référence. */
    private fun modifier(position: Int) {
        val index = entrees.size - 1 - position
        if (index !in entrees.indices) return
        val e = entrees[index]
        val d = resources.displayMetrics.density
        val marge = (16 * d).toInt()

        val champRef = EditText(this).apply {
            setText(e.reference)
            hint = "Référence"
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
        fun bouton(texte: String, delta: Int) = com.google.android.material.button.MaterialButton(this).apply {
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
        val boite = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(marge, marge / 2, marge, 0)
            addView(champRef)
            addView(ligneQte)
        }
        val fichierPhoto = store.photo(e.id)
        if (fichierPhoto.exists()) {
            vignette(fichierPhoto, 800)?.let { bmp ->
                boite.addView(ImageView(this).apply {
                    setImageBitmap(bmp)
                    adjustViewBounds = true
                    scaleType = ImageView.ScaleType.FIT_CENTER
                }, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, (220 * d).toInt()).apply { topMargin = marge / 2 })
            }
        }
        val btnPhotoSaisie = com.google.android.material.button.MaterialButton(
            this, null, com.google.android.material.R.attr.materialButtonOutlinedStyle
        ).apply {
            text = if (fichierPhoto.exists()) "📷 Remplacer la photo" else "📷 Ajouter une photo"
            visibility = if (capture != null) View.VISIBLE else View.GONE
        }
        boite.addView(btnPhotoSaisie)

        val dialogue = AlertDialog.Builder(this)
            .setTitle("Corriger la saisie")
            .setMessage("Scannée le ${e.date}")
            .setView(boite)
            .setPositiveButton("Enregistrer") { _, _ ->
                val ref = champRef.text.toString().trim()
                val q = champQte.text.toString().toIntOrNull()
                if (ref.isEmpty() || q == null) {
                    Toast.makeText(this, "Référence ou quantité invalide", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                if (ref != e.reference || q != e.quantite) {
                    store.modifier(e.id, ref, q)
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
            majStatut()
        }
        dialogue.show()
    }

    private fun supprimer(position: Int) {
        val index = entrees.size - 1 - position // liste affichée du plus récent au plus ancien
        if (index !in entrees.indices) return
        val e = entrees[index]
        AlertDialog.Builder(this)
            .setTitle("Supprimer cette saisie ?")
            .setMessage("${e.reference}  ×${e.quantite}\n${e.date}")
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
            "${it.reference}   ×${it.quantite}   (${it.date.takeLast(8)})" + if (store.aPhoto(it.id)) "  📷" else ""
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
        b.compteur.text = "v$version — ${entrees.size} saisies — $refs réf. — ${entrees.sumOf { it.quantite }} pcs\n$ligneSynchro"
    }

    // ---------- Export ----------

    private fun partager() {
        if (entrees.isEmpty()) { Toast.makeText(this, "Inventaire vide", Toast.LENGTH_SHORT).show(); return }
        val fichiers = store.exporter()
        val uris = ArrayList<Uri>(fichiers.map { FileProvider.getUriForFile(this, "$packageName.fileprovider", it) })
        val intent = Intent(Intent.ACTION_SEND_MULTIPLE).apply {
            type = if (fichiers.size > 2) "*/*" else "text/csv"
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
        val prefs = getSharedPreferences("reglages", MODE_PRIVATE)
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
        b.btnLire.visibility = if (modeTexte) View.VISIBLE else View.GONE
        b.viseur.visibility = if (modeTexte) View.GONE else View.VISIBLE
        val enAttente = store.photoEnAttente.exists()
        b.btnPhoto.text = if (enAttente) "📷 ✓" else "📷 Photo"
        b.statut.text = when {
            photoPourId != null -> "Visez le produit puis 📷 Photo (pour la saisie choisie)"
            modeTexte -> "Cadrez la référence puis LIRE (ou touche volume)"
            enPause -> "Code lu — validez, ou touchez l'image pour rescanner"
            else -> "Visez un code-barres"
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
}

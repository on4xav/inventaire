package be.on4xav.inventaire

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import java.net.Inet4Address

/**
 * Recherche automatique du Raspberry sur le Wi-Fi (mDNS / Bonjour).
 * Le Pi annonce le service "_inventaire._tcp" grâce à Avahi.
 */
class Decouverte(context: Context) {

    private val nsd = context.getSystemService(Context.NSD_SERVICE) as NsdManager

    @Volatile var adresse: String? = null
        private set
    @Volatile var nom: String? = null
        private set

    private var ecouteur: NsdManager.DiscoveryListener? = null
    private val aResoudre = ArrayDeque<NsdServiceInfo>()
    private var resolutionEnCours = false

    @Synchronized
    fun demarrer() {
        if (ecouteur != null) return
        val l = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(type: String) {}
            override fun onDiscoveryStopped(type: String) {}
            override fun onStartDiscoveryFailed(type: String, code: Int) {
                synchronized(this@Decouverte) { ecouteur = null }
            }
            override fun onStopDiscoveryFailed(type: String, code: Int) {}
            override fun onServiceFound(s: NsdServiceInfo) = resoudre(s)
            override fun onServiceLost(s: NsdServiceInfo) {
                if (s.serviceName == nom) { adresse = null; nom = null }
            }
        }
        ecouteur = l
        try {
            nsd.discoverServices(TYPE, NsdManager.PROTOCOL_DNS_SD, l)
        } catch (e: Exception) {
            ecouteur = null
        }
    }

    @Synchronized
    fun arreter() {
        ecouteur?.let { try { nsd.stopServiceDiscovery(it) } catch (_: Exception) { } }
        ecouteur = null
    }

    @Synchronized
    private fun resoudre(s: NsdServiceInfo) {
        if (resolutionEnCours) { aResoudre.addLast(s); return }
        resolutionEnCours = true
        @Suppress("DEPRECATION")
        nsd.resolveService(s, object : NsdManager.ResolveListener {
            override fun onResolveFailed(info: NsdServiceInfo, code: Int) = suivant()
            override fun onServiceResolved(info: NsdServiceInfo) {
                @Suppress("DEPRECATION")
                val hote = info.host
                if (hote is Inet4Address) {
                    adresse = "http://${hote.hostAddress}:${info.port}"
                    nom = info.serviceName
                }
                suivant()
            }
        })
    }

    @Synchronized
    private fun suivant() {
        resolutionEnCours = false
        aResoudre.removeFirstOrNull()?.let { resoudre(it) }
    }

    companion object {
        const val TYPE = "_inventaire._tcp"
    }
}

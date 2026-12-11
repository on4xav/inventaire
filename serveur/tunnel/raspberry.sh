#!/bin/bash
# Tunnel WireGuard : partie Raspberry du dépôt (il appelle le VPS ; aucun port à ouvrir sur la box).
#
#   sudo bash raspberry.sh <adresse_publique_du_VPS> <clé_publique_du_VPS>     (= configurer)
#   sudo bash raspberry.sh etat | cle | desactiver
#
# Utilisé aussi par la page Maintenance du serveur, via une copie appartenant à root :
#   /usr/local/sbin/inventaire-tunnel (voir « installer-acces » plus bas).
# La clé privée du Raspberry est créée ici et ne quitte jamais le Raspberry.
set -e
CONF=/etc/wireguard/wg0.conf
ADRESSE=10.66.0.2
CLE_RE='^[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$'

if [ "$(id -u)" != "0" ]; then echo "Lancez avec sudo : sudo bash $0 $*"; exit 1; fi

commande="$1"
case "$commande" in
  etat|cle|desactiver|configurer|installer-acces) shift ;;
  *) commande=configurer ;;
esac

case "$commande" in
configurer)
  VPS="${1%:51820}"; CLE_VPS="$2"
  if [ -z "$VPS" ] || [ -z "$CLE_VPS" ]; then
    echo "Usage : sudo bash $0 <adresse_publique_du_VPS> <clé_publique_du_VPS>"; exit 1
  fi
  if ! [[ "$VPS" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$ ]]; then
    echo "✖ Adresse du VPS invalide (adresse IP ou nom de domaine, sans http://)."; exit 1
  fi
  if ! [[ "$CLE_VPS" =~ $CLE_RE ]]; then
    echo "✖ La clé publique du VPS ne semble pas valide (44 caractères finissant par =)."; exit 1
  fi
  command -v wg >/dev/null || { apt-get update -qq && apt-get install -y -qq wireguard; }
  umask 077
  [ -f /etc/wireguard/pi.key ] || wg genkey > /etc/wireguard/pi.key
  wg pubkey < /etc/wireguard/pi.key > /etc/wireguard/pi.pub
  chmod 644 /etc/wireguard/pi.pub   # clé publique : lisible par le serveur d'inventaire
  [ -f "$CONF" ] && cp "$CONF" "$CONF.ancien"
  cat > "$CONF" <<CONFIG
[Interface]
Address = $ADRESSE/24
PrivateKey = $(cat /etc/wireguard/pi.key)

[Peer]   # VPS (point de rendez-vous)
PublicKey = $CLE_VPS
Endpoint = $VPS:51820
AllowedIPs = 10.66.0.0/24
PersistentKeepalive = 25
CONFIG
  systemctl enable -q wg-quick@wg0
  systemctl restart wg-quick@wg0
  echo "✔ Tunnel configuré sur le Raspberry ($ADRESSE)."
  echo "  Clé publique du Raspberry : $(cat /etc/wireguard/pi.pub)"
  echo "  Sur le VPS : sudo bash vps.sh ajouter raspberry $(cat /etc/wireguard/pi.pub) $ADRESSE"
  echo "  Puis ici   : ping -c 3 10.66.0.1"
  ;;
etat)
  # lignes « clé=valeur » lues par la page Maintenance
  echo "installe=$(command -v wg >/dev/null && echo oui || echo non)"
  echo "configure=$([ -f "$CONF" ] && echo oui || echo non)"
  echo "actif=$(systemctl is-active -q wg-quick@wg0 && echo oui || echo non)"
  echo "cle=$(cat /etc/wireguard/pi.pub 2>/dev/null || true)"
  if command -v wg >/dev/null && ip link show wg0 >/dev/null 2>&1; then
    echo "contact=$(wg show wg0 latest-handshakes | awk '{print $2}' | sort -n | tail -1)"
    echo "endpoint=$(wg show wg0 endpoints | awk '{print $2}' | head -1)"
  fi
  ;;
cle)
  cat /etc/wireguard/pi.pub
  ;;
desactiver)
  systemctl disable -q --now wg-quick@wg0 || true
  echo "Tunnel désactivé (configuration gardée)."
  ;;
installer-acces)
  # Une seule fois, en SSH : autorise la page Maintenance à piloter le tunnel (et seulement ça).
  UTIL="${SUDO_USER:-pi}"
  install -m 755 -o root -g root "$0" /usr/local/sbin/inventaire-tunnel
  echo "$UTIL ALL=(root) NOPASSWD: /usr/local/sbin/inventaire-tunnel" > /etc/sudoers.d/inventaire-tunnel
  chmod 440 /etc/sudoers.d/inventaire-tunnel
  visudo -cq -f /etc/sudoers.d/inventaire-tunnel
  command -v wg >/dev/null || { apt-get update -qq && apt-get install -y -qq wireguard; }
  echo "✔ La page Maintenance peut maintenant configurer le tunnel (utilisateur : $UTIL)."
  ;;
esac

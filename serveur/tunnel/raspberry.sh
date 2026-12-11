#!/bin/bash
# Tunnel WireGuard : partie Raspberry du dépôt (il appelle le VPS ; aucun port à ouvrir sur la box).
#
#   sudo bash raspberry.sh <adresse_publique_du_VPS> <clé_publique_du_VPS>
#   ex. sudo bash raspberry.sh 51.68.12.34 AbCdEf...=
#
# La clé privée du Raspberry est créée ici et ne quitte jamais le Raspberry.
set -e
CONF=/etc/wireguard/wg0.conf
VPS="$1"; CLE_VPS="$2"
ADRESSE=10.66.0.2

if [ "$(id -u)" != "0" ]; then echo "Lancez avec sudo : sudo bash $0 $*"; exit 1; fi
if [ -z "$VPS" ] || [ -z "$CLE_VPS" ]; then
  echo "Usage : sudo bash $0 <adresse_publique_du_VPS> <clé_publique_du_VPS>"; exit 1
fi
if ! [[ "$CLE_VPS" =~ ^[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$ ]]; then
  echo "✖ La clé publique du VPS ne semble pas valide (44 caractères finissant par =)."; exit 1
fi
VPS="${VPS%:51820}"   # si on a collé « adresse:51820 »

apt-get update -qq
apt-get install -y -qq wireguard
umask 077
[ -f /etc/wireguard/pi.key ] || wg genkey > /etc/wireguard/pi.key
wg pubkey < /etc/wireguard/pi.key > /etc/wireguard/pi.pub
[ -f "$CONF" ] && cp "$CONF" "$CONF.ancien" && echo "(ancienne configuration gardée dans $CONF.ancien)"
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
echo
echo "✔ Tunnel configuré sur le Raspberry ($ADRESSE)."
echo "  Clé publique du Raspberry (à ajouter sur le VPS) :"
echo "    $(cat /etc/wireguard/pi.pub)"
echo "  Sur le VPS, lancez ensuite :"
echo "    sudo bash vps.sh ajouter raspberry $(cat /etc/wireguard/pi.pub) $ADRESSE"
echo "  Puis vérifiez ici :  ping -c 3 10.66.0.1"

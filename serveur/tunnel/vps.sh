#!/bin/bash
# Tunnel WireGuard : partie VPS (point de rendez-vous entre le dépôt et le magasin).
#
#   1) Installation :            sudo bash vps.sh
#   2) Ajouter un appareil :     sudo bash vps.sh ajouter <nom> <clé_publique> <adresse_tunnel>
#        ex. raspberry du dépôt : sudo bash vps.sh ajouter raspberry AbC...= 10.66.0.2
#            teltonika magasin  : sudo bash vps.sh ajouter teltonika XyZ...= 10.66.0.3
#   3) Voir l'état :             sudo bash vps.sh etat
#
# Aucune clé n'est dans ce script : elles sont créées sur la machine et y restent.
set -e
CONF=/etc/wireguard/wg0.conf
PORT=51820
RESEAU_VPS=10.66.0.1/24

if [ "$(id -u)" != "0" ]; then echo "Lancez avec sudo : sudo bash $0 $*"; exit 1; fi

case "${1:-installer}" in
installer)
  apt-get update -qq
  apt-get install -y -qq wireguard iptables
  umask 077
  [ -f /etc/wireguard/vps.key ] || wg genkey > /etc/wireguard/vps.key
  wg pubkey < /etc/wireguard/vps.key > /etc/wireguard/vps.pub
  if [ ! -f "$CONF" ]; then
    cat > "$CONF" <<CONFIG
[Interface]
Address = $RESEAU_VPS
ListenPort = $PORT
PrivateKey = $(cat /etc/wireguard/vps.key)
# le VPS relaie entre le dépôt et le magasin
PostUp = iptables -A FORWARD -i wg0 -o wg0 -j ACCEPT
PostDown = iptables -D FORWARD -i wg0 -o wg0 -j ACCEPT
CONFIG
  else
    echo "(configuration déjà présente : gardée)"
  fi
  echo "net.ipv4.ip_forward=1" > /etc/sysctl.d/99-wireguard.conf
  sysctl -q --system
  if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
    ufw allow $PORT/udp >/dev/null && echo "Pare-feu ufw : port $PORT/udp ouvert"
  fi
  systemctl enable -q wg-quick@wg0
  systemctl restart wg-quick@wg0
  echo
  echo "✔ VPS prêt."
  echo "  Clé publique du VPS (à donner au Raspberry et au Teltonika) :"
  echo "    $(cat /etc/wireguard/vps.pub)"
  echo "  Adresse publique du VPS :"
  echo "    $(curl -4 -s --max-time 5 ifconfig.me || echo '(voir l espace client OVH)')"
  ;;
ajouter)
  NOM="$2"; CLE="$3"; IP="$4"
  if [ -z "$NOM" ] || [ -z "$CLE" ] || [ -z "$IP" ]; then
    echo "Usage : sudo bash $0 ajouter <nom> <clé_publique> <adresse_tunnel, ex. 10.66.0.2>"; exit 1
  fi
  if ! [[ "$CLE" =~ ^[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$ ]]; then
    echo "✖ Cette clé publique ne semble pas valide (44 caractères finissant par =)."; exit 1
  fi
  if ! [[ "$IP" =~ ^10\.66\.0\.([2-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-4])$ ]]; then
    echo "✖ Adresse tunnel attendue : 10.66.0.2 à 10.66.0.254"; exit 1
  fi
  if grep -q "$CLE" "$CONF"; then echo "Cet appareil est déjà dans la configuration."; exit 0; fi
  if grep -q "AllowedIPs = $IP/32" "$CONF"; then echo "✖ L'adresse $IP est déjà utilisée."; exit 1; fi
  cat >> "$CONF" <<CONFIG

[Peer]   # $NOM
PublicKey = $CLE
AllowedIPs = $IP/32
CONFIG
  wg syncconf wg0 <(wg-quick strip wg0)
  echo "✔ $NOM ajouté ($IP)."
  ;;
etat)
  wg show
  ;;
*)
  echo "Commandes : (rien) | ajouter <nom> <clé> <ip> | etat"; exit 1
  ;;
esac

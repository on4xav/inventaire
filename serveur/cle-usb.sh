#!/bin/bash
# Prépare le Raspberry pour copier les sauvegardes sur une clé USB (à lancer une seule fois) :
#   sudo bash ~/inventaire/serveur/cle-usb.sh
#
# La clé doit être formatée en FAT32 ou exFAT (c'est le cas de presque toutes les clés neuves)
# et porter le nom SAUVEGARDE (sous Windows : clic droit sur la clé > Renommer).
# Elle est montée automatiquement dans /media/sauvegarde dès qu'on y accède, et démontée
# après une minute sans activité : on peut alors la retirer sans risque.
set -e
if [ "$(id -u)" != "0" ]; then echo "Lancez avec sudo : sudo bash $0"; exit 1; fi
UTIL="${SUDO_USER:-pi}"
U=$(id -u "$UTIL"); G=$(id -g "$UTIL")
apt-get install -y -qq exfatprogs dosfstools >/dev/null 2>&1 || true
mkdir -p /media/sauvegarde
LIGNE="LABEL=SAUVEGARDE /media/sauvegarde auto nofail,noatime,x-systemd.automount,x-systemd.idle-timeout=60,x-systemd.device-timeout=3,uid=$U,gid=$G,umask=022 0 0"
if grep -q "LABEL=SAUVEGARDE" /etc/fstab; then
  echo "(déjà configuré dans /etc/fstab)"
else
  cp /etc/fstab /etc/fstab.avant-cle-usb
  echo "$LIGNE" >> /etc/fstab
fi
systemctl daemon-reload
systemctl restart media-sauvegarde.automount 2>/dev/null || true
echo "✔ Prêt : branchez une clé nommée SAUVEGARDE (FAT32 ou exFAT)."
echo "  Elle apparaîtra dans Maintenance > Sauvegardes ; chaque sauvegarde y sera copiée."
ls /media/sauvegarde >/dev/null 2>&1 && echo "  Clé détectée : $(df -h /media/sauvegarde | tail -1 | awk '{print $4}') libres." || echo "  (aucune clé branchée pour l'instant)"

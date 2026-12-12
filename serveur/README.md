# Serveur d'inventaire sur Raspberry Pi

Reçoit les saisies de l'appli Inventaire par le Wi-Fi local, affiche les totaux en direct
et exporte les CSV pour Excel.

## Installation sur un Raspberry vierge (le plus simple)

Une seule commande, avec l'utilisateur normal (pas `sudo`) :

```bash
curl -sSL https://raw.githubusercontent.com/on4xav/inventaire/main/serveur/installer.sh | bash
```

Elle installe les logiciels, télécharge le programme dans `~/inventaire`, crée le démarrage automatique
(quel que soit le nom d'utilisateur) et l'annonce Wi-Fi pour l'appli. On peut la relancer sans risque.

## Installation à la main (détail)

```bash
sudo apt update && sudo apt install -y git python3-flask
cd ~
git clone https://github.com/on4xav/inventaire.git
cd inventaire/serveur
python3 serveur_inventaire.py        # test : Ctrl+C pour arrêter
```

Depuis un PC du même réseau : `http://<nom-du-pi>.local:5000`
(le nom s'obtient avec `hostname`, par ex. `http://raspberrypi.local:5000`).

### Annonce sur le réseau (l'appli trouve le Pi toute seule)

```bash
sudo cp inventaire-avahi.service /etc/avahi/services/inventaire.service
```

Avahi est installé d'office sur Raspberry Pi OS et prend le fichier en compte immédiatement.

### Démarrage automatique

Si votre utilisateur n'est pas `pi`, corrigez `User=` et les chemins dans `inventaire.service`, puis :

```bash
sudo cp inventaire.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now inventaire
sudo systemctl status inventaire     # doit afficher "active (running)"
```

## Mise à jour

Le plus simple : page **Mise à jour** du site (`http://<nom-du-pi>.local:5000/maj`).
Le serveur vérifie GitHub toutes les 15 minutes ; quand une nouvelle version existe, un bandeau
l'indique et le bouton **Mettre à jour maintenant** fait `git pull` puis redémarre le serveur tout seul.

À la main, c'est la même chose :

```bash
cd ~/inventaire && git pull && sudo systemctl restart inventaire
```

La base `inventaire.db` n'est pas dans git : elle n'est jamais écrasée par une mise à jour.

## Fiches articles

Page **Articles** : chaque référence a une fiche (nom, catégorie, prix par pièce, pièces par carton,
cartons par gros carton, emplacement habituel), modifiable et créée automatiquement à la première saisie.
On peut aussi créer un article à l'avance (il apparaît alors dans « Pas encore comptés » sur le téléphone).
Catégorie et prix modifiés sont appliqués aux saisies de l'inventaire en cours, et les téléphones
récupèrent les fiches automatiquement.

## Sur le téléphone

Rien à configurer : l'appli cherche le Pi sur le Wi-Fi et le retrouve même si son IP change.
Le bouton ⚙ montre le Pi trouvé, permet de donner un nom au téléphone et, au besoin,
de forcer une adresse à la main.
La ligne sous le compteur indique « ✓ tout est envoyé » ou le nombre de saisies en attente.
Toucher cette ligne force un envoi immédiat. Sans réseau, les saisies restent sur le téléphone
et partent automatiquement dès que le Pi est de nouveau joignable (essai toutes les 30 s).

Le téléphone et le Pi doivent être sur le même réseau Wi-Fi (certains Wi-Fi « invités »
bloquent la découverte entre appareils).

## Compter avec un iPhone (ou n'importe quel téléphone)

Ouvrir `http://inventaire.local:5000/mobile` dans Safari, puis Partager → « Sur l'écran d'accueil ».
Même déroulé que l'appli Android : emplacement → article → quantité, scan du code-barres par photo,
photo du produit, « remplacer / ajouter », recomptages. Les saisies non envoyées restent sur le téléphone
et partent dès que le Raspberry répond.

## Tunnel dépôt ⇄ magasin (WireGuard via le VPS, aucun port ouvert sur les box)

Le Raspberry (dépôt) et le routeur du magasin appellent tous les deux le VPS ; dans le tunnel :
VPS = 10.66.0.1, Raspberry = 10.66.0.2, routeur du magasin = 10.66.0.3.
Au magasin, le serveur s'ouvre à `http://10.66.0.2:5000`.

1. Sur le VPS : `sudo bash vps.sh` → affiche la clé publique du VPS et son adresse publique.
2. Sur le Raspberry : `sudo bash ~/inventaire/serveur/tunnel/raspberry.sh <adresse_VPS> <clé_publique_VPS>`
   → affiche la clé publique du Raspberry et la commande à lancer sur le VPS.
3. Sur le VPS : `sudo bash vps.sh ajouter raspberry <clé_publique_Raspberry> 10.66.0.2`
4. Test sur le Raspberry : `ping -c 3 10.66.0.1`

Récupérer vps.sh sur le VPS :
`curl -sSLO https://raw.githubusercontent.com/on4xav/inventaire/main/serveur/tunnel/vps.sh`

Aucune clé dans le dépôt : chaque machine crée la sienne et ne transmet que sa clé publique.

Depuis la page Maintenance (carte « Tunnel vers le magasin ») : lancer une seule fois en SSH
`sudo bash ~/inventaire/serveur/tunnel/raspberry.sh installer-acces`, puis l'adresse et la clé du VPS
se saisissent dans la page (état, test et commande à coller sur le VPS y sont affichés).

## Sauvegardes

Page Maintenance → « Sauvegardes » : une sauvegarde automatique par jour (14 gardées dans `serveur/sauvegardes/`),
bouton pour en faire une et la télécharger, et restauration (depuis une sauvegarde du Raspberry ou un .zip téléchargé ;
l'état actuel est sauvegardé avant). Une sauvegarde contient la base `inventaire.db`, `photos/` et `donnees/`.
Pensez à en télécharger une régulièrement sur un PC (la carte SD peut lâcher).

### Copie sur une clé USB

Nommer la clé `SAUVEGARDE` (FAT32 ou exFAT), puis une seule fois en SSH : `sudo bash ~/inventaire/serveur/cle-usb.sh`.
La clé se monte toute seule dans `/media/sauvegarde` ; chaque sauvegarde y est copiée (dossier `inventaire-sauvegardes`,
60 gardées). Elle se démonte après une minute d'inactivité : on peut la retirer sans risque.


## Imprimante tickets et tiroir-caisse

Réglages : **Maintenance → Imprimante tickets et tiroir-caisse**.

- **Imprimante branchée sur le PC de caisse** (USB, série, ou installée dans Windows) : le PC de caisse fait tourner
  le *pont d'impression* (`pont-caisse/pont_caisse.py`, Python 3 seul, n'écoute que sur 127.0.0.1:8765).
  Installation sous Linux, sur le PC de caisse : `curl -fsSL http://<serveur>:5000/pont-caisse/installer-linux.sh | bash`
  (service `pont-caisse`, démarre avec le PC). Sous Windows : voir la tuile (pont_caisse.py + demarrer-pont.bat).
- **Imprimante réseau** (port 9100) : le serveur lui envoie lui-même le ticket.
- **Tiroir** : branché sur l'imprimante (impulsion ESC p) ou module USB de tiroir (port série via le pont) ;
  ouverture à chaque vente en espèces, à chaque vente, ou seulement avec le bouton « 💰 Tiroir » de la caisse.
- Tickets ESC/POS 80 ou 58 mm, logo (Pillow : `sudo apt install python3-pil`), coupe du papier.

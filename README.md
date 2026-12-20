# Looper Pi

Looper Pi cible un **Raspberry Pi 4 avec 2 Go de RAM et Raspberry Pi OS Lite**.
L'installation modulaire prépare JACK2, le transport JACK, SooperLooper,
Hydrogen, MIDI Python et un configurateur audio web sur le réseau local.

## État actuel

Les installateurs et la page de configuration audio sont implémentés. Les
paquets disponibles sont vérifiés après installation et les scripts peuvent
être relancés. **L'ensemble n'a pas encore été validé sur le Raspberry Pi ni
avec l'interface audio réelle.** Les commandes de transport/loops/Drummer, les
services SooperLooper et Hydrogen, ainsi que leurs mappings restent à
implémenter après vérification de leurs API et interfaces sur la cible.

## Architecture

JACK2 fournit l'audio et `jack_transport` est destiné à servir de référence de
position et de tempo. Sur Trixie, `jack-example-tools` fournit cette commande;
sur les suites où ce paquet n'est pas disponible, l'installeur choisit
`jackd2`. Le configurateur actuel règle l'audio JACK, mais le transport n'est
pas encore piloté depuis l'interface web.

SooperLooper est installé depuis APT lorsqu'un paquet est disponible. Si la
distribution n'en fournit pas, l'installeur construit le paquet Debian
SooperLooper 1.7.8 depuis ses sources épinglées et vérifiées par SHA-256, avec
un seul job de compilation pour limiter la mémoire consommée. Le build adapte
les callbacks OSC du moteur, de `slconsole` et de l'interface graphique à
`liblo` 0.32+ (Trixie). Aucun service, contrôle de loops ou lien au transport
n'est encore activé.

Hydrogen, `hydrogen-data`, `python3-mido` et `python3-rtmidi` sont installés.
Les ports et commandes MIDI d'Hydrogen ne sont volontairement pas mappés
avant vérification sur l'appareil cible.

## Installation

L'installation complète télécharge, valide puis lance les modules dans l'ordre
de dépendance :

| Script | Responsabilité |
| --- | --- |
| `install-server.sh` | Vérifie Raspberry Pi OS Lite, Pi 4 et 2 Go; installe les prérequis communs |
| `install-audio.sh` | JACK2, permissions temps réel ciblées, runtime et unité audio utilisateur |
| `install-transport.sh` | Installe le paquet fournissant réellement `jack_transport` et vérifie la commande |
| `install-looper.sh` | Installe SooperLooper depuis APT ou compile le paquet Debian épinglé |
| `install-drummer.sh` | Hydrogen, ses données, `mido` et `python-rtmidi` |
| `install-web.sh` | Configurateur audio léger sur le port 80, service système non-root et Avahi |
| `install-all.sh` | Téléchargement, validation, cache, reprise et orchestration |

Sur le Raspberry Pi :

```bash
git clone https://github.com/bevibes-ESP32/Looper-Pi.git
cd Looper-Pi
bash install-all.sh
```

Les installateurs et le runtime web/audio sont téléchargés depuis la branche
GitHub `main` en HTTPS. Les changements locaux non publiés ne sont donc pas
utilisés sur le Pi.

L'orchestrateur doit être lancé par le compte utilisateur normal, sans `sudo`.
Il vérifie tous les installateurs avant le début; `--only` permet de lancer un
module de façon isolée :

```bash
bash install-all.sh --only install-web.sh
```

L'installateur audio ajoute l'utilisateur au groupe `audio` et configure les
limites PAM si nécessaire. Si ces changements ont été faits, l'installation
complète s'interrompt avec le code `75`; déconnectez-vous puis reconnectez-vous
et relancez `bash install-all.sh` pour reprendre. Aucun redémarrage n'est
effectué automatiquement. L'installation SooperLooper depuis les sources peut
prendre du temps sur le Pi 2 Go et ajoute les dépendances de compilation sans
les désinstaller ensuite.

Options de `install-all.sh` :

```bash
bash install-all.sh --help
bash install-all.sh --repair
bash install-all.sh --refresh
bash install-all.sh --reset-progress
```

`--repair` retélécharge et valide tous les modules puis les relance depuis le
début. Il ne désinstalle pas les composants au préalable; les installeurs
vérifient et réutilisent les paquets déjà présents. Si un téléchargement ou sa
validation échoue, le point de reprise antérieur est conservé.

## Configurateur audio

Après l'installation complète, ouvrez l'adresse affichée par l'installeur,
généralement `http://<nom-du-Pi>.local/` (port 80). Avahi est utilisé pour le
nom `.local`. La page permet de choisir une seule carte ALSA commune à la
capture et à la lecture, puis la source physique d'entrée si le pilote l'expose
(par exemple Mic In, Line In ou Instrument). Les cartes sont affichées avec le
fabricant/modèle donné par udev lorsqu'il existe, complété par le nom ALSA;
l'identifiant technique utilisé par JACK reste interne. L'entrée et la sortie
sont fixes en stéréo, sans sélection mono ni choix de cartes séparées.

Les fréquences sont sondées via ALSA en stéréo pour la carte sélectionnée. Le
menu affiche les fréquences usuelles acceptées par la capture et la lecture.
Cette sonde peut interrompre momentanément JACK et les loops; elle ne couvre
pas nécessairement les fréquences non standard d'un matériel particulier. La
source physique ALSA sélectionnée est réappliquée au démarrage du service audio.

Les tailles de buffer proposées sont 64, 128, 256, 512, 1024 et 2048 frames;
16 et 32 frames sont exclus car ils provoquent des artefacts sur l'installation
visée. Ces valeurs ne sont pas détectées automatiquement selon la carte son.
La page estime la latence théorique JACK par sens avec
`buffer × périodes / fréquence`. Cette estimation ne comprend pas les délais
propres à l'interface, aux convertisseurs ou aux pilotes et n'est pas une
mesure de latence aller-retour. À l'application, JACK est redémarré et vérifié
pour confirmer que ses ports stéréo sont disponibles; en cas d'échec, le journal
du service est affiché. La stabilité reste à tester avec l'interface réelle.

La case de monitoring direct contrôle les connexions stéréo JACK. Pour éviter
un chemin matériel parallèle sans latence, le service maintient à zéro le
contrôle ALSA `Monitor Playback Volume` lorsqu'il existe et mémorise son niveau
initial dans la configuration, sans le réactiver automatiquement. Les cartes
sans ce contrôle restent pilotées par les connexions JACK uniquement.
Enregistrer et appliquer les réglages redémarre JACK; le bouton
« Redémarrer JACK » relance la configuration actuellement enregistrée et
vérifie la disponibilité de ses ports. Ces actions peuvent couper l'audio et
interrompre les loops.

La page affiche aussi un compteur réinitialisable des messages XRUN écrits par
JACK dans le journal de `looper-pi-audio.service`. Il suit le journal de façon
événementielle, sans client JACK ni interrogation régulière du serveur audio;
la page web actualise l'affichage toutes les 5 secondes seulement lorsqu'elle
est visible. Le compteur commence au démarrage du service web et se réinitialise
si ce service redémarre. Il mesure les messages XRUN journalisés, pas un compteur
matériel indépendant; l'accès au journal utilisateur doit être disponible pour
que le suivi fonctionne.

Le service web système s'exécute sous le compte de l'opérateur, sans privilèges
root, et reçoit uniquement `CAP_NET_BIND_SERVICE` pour écouter sur le port 80.
Il n'a pas d'authentification et est accessible sur le réseau local; gardez-le
sur un réseau de confiance et **ne redirigez pas le port 80 vers Internet**.
Le monitoring, les buffers stables et la latence doivent être testés avec
l'interface audio réelle.

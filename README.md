# Looper Pi

Looper Pi est un projet de looper audio autonome pour **Raspberry Pi 4 avec
2 Go de RAM et Raspberry Pi OS Lite**. Il vise à réunir JACK2, SooperLooper,
Hydrogen, MIDI Python et une interface web locale, en gardant le transport
musical indépendant des applications qui le suivent.

> **État du dépôt : remise à zéro en cours.** Le code et les scripts
> d'installation sont des fichiers squelettes vides. Les commandes ci-dessous
> décrivent l'installation prévue; elles ne sont pas encore opérationnelles.
> Ne lancez pas les scripts en attendant leur réimplémentation.

## Fonctionnement visé

### Transport et audio

JACK2 fournit le serveur audio. `jack_transport` est l'autorité commune pour
le tempo, le temps et la position en mesures. L'utilisateur doit pouvoir
démarrer ou arrêter le transport indépendamment du Drummer et du looper.
Hydrogen ou SooperLooper qui termine, s'arrête ou redémarre ne doit jamais
arrêter le transport JACK.

La configuration audio visera une latence basse et une exécution fiable sur
le Pi 4. Les permissions temps réel et les paramètres JACK seront configurés
de façon ciblée puis validés avec l'interface audio choisie. Les performances
dépendent du matériel USB et du réglage effectif; aucune valeur de latence ne
sera promise sans mesure.

### Loops

SooperLooper gère les loops et suit le transport JACK. La première version
vise quatre loops indépendantes, avec enregistrement, overdub, lecture,
arrêt, mute, effacement et réglages par loop lorsque ces opérations sont
prises en charge par la version installée. Les actions et leur état doivent
être visibles dans l'interface web.

### Drummer

Hydrogen fournit le Drummer et suit le tempo et la position de JACK. Le
transport peut tourner sans jouer les drums. Une action Play du Drummer doit
le faire rejoindre à la prochaine limite de mesure, sans démarrer le
transport. Arrêter ou muter le Drummer, ou atteindre la fin du morceau, ne
doit interrompre ni le transport ni les loops. La lecture en boucle et le
comportement de synchronisation devront être vérifiés sur la version de
Hydrogen installée.

Le chemin de commande MIDI utilisera `mido` avec `python-rtmidi`. Les ports,
messages et mappings ne seront définis qu'après vérification des capacités
MIDI réelles d'Hydrogen et du matériel utilisé.

### Interface web et services

Une interface web adaptée au téléphone et à l'ordinateur montrera les états
JACK, transport, SooperLooper et Hydrogen. Elle fournira des commandes
distinctes pour le transport, les loops et le Drummer et affichera clairement
les erreurs. L'accès sera destiné au réseau local; ne pas exposer le service à
Internet.

Les services systemd seront séparés. En particulier, l'arrêt ou la défaillance
du Drummer ne doit pas entraîner l'arrêt de JACK, du transport ou de
SooperLooper.

## Installation prévue

L'installation sera pilotée par `install-all.sh`, qui téléchargera, validera
et lancera les installateurs spécialisés dans l'ordre requis :

| Script | Responsabilité prévue |
| --- | --- |
| `install-server.sh` | Prérequis Raspberry Pi OS, dépendances communes et permissions ciblées |
| `install-transport.sh` | JACK2, préparation audio temps réel et `jack_transport` |
| `install-looper.sh` | SooperLooper, connexions JACK et service |
| `install-drummer.sh` | Hydrogen, données nécessaires, `mido`, `python-rtmidi` et service |
| `install-web.sh` | Application web et service |
| `install-all.sh` | Téléchargement, validation et orchestration des modules |

Une fois l'installeur implémenté, la procédure prévue sera :

```bash
git clone https://github.com/bevibes-ESP32/Looper-Pi.git
cd Looper-Pi
bash install-all.sh
```

Le processus devra être relançable, signaler chaque échec et ne pas redémarrer
automatiquement le Raspberry Pi. Si un redémarrage est nécessaire, l'installeur
l'expliquera et laissera l'utilisateur le faire.

## Arborescence de départ

- `install-*.sh` : points d'entrée réservés aux modules d'installation.
- `scripts/` : aides de préparation et de diagnostic système/audio.
- `audio/` : exécution et coordination JACK/transport.
- `looper/` : intégration SooperLooper.
- `drummer/` : intégration Hydrogen et commandes MIDI.
- `midi/` : dépendances et composants MIDI Python.
- `web/` : serveur et interface.
- `systemd/` : unités de services indépendants.
- `tests/` : tests unitaires et d'intégration.
- `.github/agents/looper-pi.agent.md` : consignes de travail de l'agent Copilot du projet.

Les fichiers présents dans ces répertoires sont actuellement vides. Ce dépôt
ne fournit donc pas encore d'installeur, de services démarrables ou de
fonctionnalités vérifiées.

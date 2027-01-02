# Looper Pi

Looper Pi cible un **Raspberry Pi 4 avec 2 Go de RAM et Raspberry Pi OS Lite**.
L'installation modulaire prépare JACK2, le transport JACK, SooperLooper,
Hydrogen, MIDI Python et un configurateur audio web sur le réseau local.

## État actuel

Les installateurs, les commandes de base du transport JACK et le configurateur
audio sont implémentés. L'interface web présente une coquille commune avec les
pages LOOPER, DRUMMER et SETUP; les réglages audio restent accessibles dans
SETUP. Les quatre pistes LOOPER sont reliées à SooperLooper 1.7.8 par OSC natif;
DRUMMER reste un emplacement visuel sans commandes moteur. L'intégration des
pistes attend encore une validation sur le Raspberry Pi et son interface audio.
Les paquets disponibles sont vérifiés après installation et les scripts peuvent
être relancés. **L'ensemble n'a pas encore été validé sur le Raspberry Pi ni
avec l'interface audio réelle.** Le Drummer, ses services et mappings restent
à implémenter après vérification des interfaces MIDI d'Hydrogen sur la cible.

## Architecture

JACK2 fournit l'audio et constitue l'unique référence de tempo et de position.
`install-transport.sh` installe `jack_transport` (fourni par
`jack-example-tools` sur Trixie, sinon par `jackd2`) ainsi que
`python3-jack-client`. Un service utilisateur maintient un client JACK comme
maître timebase et expose son état/commandes à la page web par une socket Unix
privée. Il ne lance pas un client JACK par rafraîchissement. Play localise le
transport à la frame zéro avant de démarrer; Stop arrête le transport sans
arrêter JACK ni les services audio. Tempo et signature peuvent être modifiés
pendant la lecture et prennent effet à la mesure suivante; à l'arrêt ils sont
appliqués immédiatement. Chaque nouveau démarrage Pi remet temporairement le
tempo à 120 BPM, la signature à 4/4, arrête le transport et revient à la frame
zéro.
Lorsqu'une réinstallation actualise le runtime transport, seul le service
transport est relancé s'il était actif; JACK audio n'est pas redémarré.
Les signatures proposées sont 2/4, 3/4, 4/4, 5/4, 6/8, 7/8, 9/8 et 12/8. La
timeline affiche deux subdivisions par temps JACK. Pour un dénominateur autre
que 4, le BPM correspond à l'unité de note indiquée par le dénominateur (par
exemple croche/minute en 6/8).

Le maître timebase appelle un callback Python dans le cycle JACK. L'accès aux
positions passe par libjack avec une structure dont l'alignement respecte
l'architecture; cela évite le layout CFFI compacté incompatible avec JACK sur
ARM. Le callback Python peut toujours être affecté par le GIL et le
ramasse-miettes; l'impact CPU et l'absence d'XRUN doivent donc être mesurés
sur le Pi, en particulier aux petits buffers. Un autre client timebase déjà
actif empêche explicitement le service de prendre la maîtrise.
Hydrogen n'est pas encore relié ou testé comme client de transport; ses
contrôles et sa synchronisation doivent être validés sur l'appareil cible.

Le service transport fournit aussi un métronome facultatif dans son client
JACK. Les clics WAV suivent la position BBT publiée par JACK et accentuent le
premier temps de chaque mesure; tempo, signature et lecture restent ceux du
transport. Le bouton et le choix compact de son n'arrêtent ni ne redémarrent
JACK. Seuls les presets disponibles à la fréquence JACK active sont proposés.
Le callback audio Python et les sons doivent être testés pour les XRUN sur le
Pi et l'interface audio cible.

Une mesure diagnostic facultative des callbacks est disponible dans
`GET /transport/status`, sous `callback_timing`. Elle est désactivée par
défaut. Sur le Pi, envoyer `SIGUSR1` au PID principal de
`looper-pi-transport.service` démarre la capture; répéter la commande l'arrête :

```bash
kill -USR1 "$(systemctl --user show --property=MainPID --value looper-pi-transport.service)"
```

La capture préalloue les échantillons pour environ six minutes à 44,1 kHz /
64 frames et ne calcule les statistiques qu'après son arrêt. Si
`dropped_samples` est non nul, la capture est incomplète. Les percentiles ont
une résolution de 1 µs et indiquent explicitement un dépassement de la plage
de l'histogramme. La durée mesurée commence à l'entrée du callback Python et
n'inclut donc pas une éventuelle attente préalable du GIL.

SooperLooper est installé depuis APT lorsqu'un paquet est disponible. Si la
distribution n'en fournit pas, l'installeur construit le paquet Debian
SooperLooper 1.7.8 depuis ses sources épinglées et vérifiées par SHA-256, avec
un seul job de compilation pour limiter la mémoire consommée. Le build adapte
les callbacks OSC du moteur, de `slconsole` et de l'interface graphique à
`liblo` 0.32+ (Trixie). L'interface web interroge un moteur existant sur
`127.0.0.1:9951`, vérifie sa version et ses quatre pistes, puis lit ses états
OSC avant d'envoyer une commande. Si le moteur est absent ou incompatible, les
boutons sont désactivés et l'erreur est affichée. `install-looper.sh` installe
le binaire, le garde-fou SooperLooper et son service utilisateur. Ce service
est démarré avec JACK, initialise le backend puis signale son état runtime au
service Web.
Chaque piste expose aussi son niveau de crête natif `out_peak_meter` par
`register_auto_update` (intervalle demandé : 100 ms). Le client OSC conserve
seulement la dernière valeur; la réponse `/looper/status` existante la regroupe
avec les états et reste interrogée à 400 ms. Le navigateur lisse l'affichage
localement, sans requête supplémentaire. L'amplitude 1 correspond à 0 dB et
les valeurs supérieures indiquent une saturation. Cette mesure reste à valider
sur le Raspberry Pi et avec l'interface audio réelle.

Le volume de chaque piste utilise le contrôle OSC natif `wet`, limité à 0–100 %.
Le PAN utilise les contrôles stéréo `pan_1` et `pan_2` selon un rotacteur
normalisé : `pan_1=max(0, 2u-1)` et `pan_2=min(1, 2u)`. La position centrale
conserve ainsi la séparation gauche/droite d'origine. Après chaque écriture,
l'interface relit la valeur du moteur avant de la confirmer; aucun polling
supplémentaire ni changement du routage JACK n'est introduit.

Avant toute commande de piste, Looper-Pi vérifie et centralise la configuration
temporelle SooperLooper en modes SINGLE et MULTI : source JACK, `sync` et
`playback_sync` actifs, Quantize Cycle, Relative Sync et Round désactivés.
`eighth_per_cycle` est recalculé depuis la signature BBT JACK
(`beats_per_bar × 8 / beat_type`) plutôt que fixé à 8. Les contrôles ne sont
réécrits que lorsqu'une lecture OSC préalable montre un écart; la configuration
est ensuite relue et doit être confirmée avant la commande.

Le `ExecStartPost` du service SooperLooper vide les quatre pistes, choisit
MULTI et applique SYNC ON avec Quantize Cycle, Relative Sync/Round OFF,
latences autoset, volume 100 % et pan centre. Après confirmation complète, il
écrit l'état runtime de la session dans `XDG_RUNTIME_DIR`. Le service Web attend
ce fichier avant d'ouvrir son serveur ; il n'initialise aucun réglage. Le bouton
SYNC bascule encore globalement les quatre pistes pendant la session, mais son
choix n'est plus conservé entre boots. Un redémarrage du Web conserve le mode et
SYNC actifs via l'état runtime. Il n'envoie aucune commande au transport JACK.

Sur chaque piste, l'appui court du bouton principal sélectionne `record`,
`overdub` ou `mute_off` d'après l'état OSC; son appui long alterne les requêtes
natives `undo` et `redo`. Le bouton secondaire envoie `mute_on` en appui court
et `undo_all` en appui long. Dans SooperLooper 1.7.8, `undo_all` est réversible
par REDO et ne constitue pas un effacement permanent. L'OSC ne publie pas la
disponibilité UNDO/REDO; l'alternance locale est indicative et peut diverger
après une commande externe ou une opération native non observable. Les états
visuels restent fondés sur les valeurs SooperLooper confirmées, avec les
transitions quantifiées représentées comme en attente. Pour REC, l'application
interroge le transport et attend un état rolling avec BBT avant d'envoyer la
commande; elle n'appelle `play` qu'après confirmation d'un état arrêté. SINGLE
garde au plus une piste audible et une opération REC/OVERDUB à la fois; les
autres pistes sont mutées par `mute_on` sans arrêter leur lecture interne. Lors
du passage MULTI vers SINGLE, la piste engagée en REC/OVERDUB est conservée si
elle est unique; sinon, la piste audible au plus petit index est conservée.
Le changement n'est confirmé qu'après relecture des états OSC; une erreur ou
un délai laisse le mode précédent et les mutes déjà appliqués en place. Les
actions susceptibles de rendre une piste audible réconcilient d'abord les
autres pistes. En MULTI, les pistes restent indépendantes et aucune action ne
mute les autres. Le premier statut OSC après l'initialisation conserve le mode MULTI et réconcilie
les pistes; si SooperLooper est absent, incomplet ou en transition trop
longtemps, l'interface expose une erreur au lieu d'inventer un état. Les
clients OSC/MIDI externes peuvent contourner cette politique; l'exclusivité
n'est donc pas atomique face à eux.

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
| `install-transport.sh` | Installe `jack_transport`, le maître timebase, le métronome et son service utilisateur |
| `install-looper.sh` | Installe SooperLooper depuis APT ou compile le paquet Debian épinglé |
| `install-drummer.sh` | Hydrogen, ses données, `mido` et `python-rtmidi` |
| `install-web.sh` | Configurateur audio/transport et commandes OSC SooperLooper sur le port 80, service système non-root et Avahi |
| `install-all.sh` | Téléchargement, validation, cache, reprise et orchestration |

Sur le Raspberry Pi :

```bash
git clone --branch transport-baseline --single-branch https://github.com/bevibes-ESP32/Looper-Pi.git ~/Looper-Pi
cd ~/Looper-Pi
bash install-all.sh
```

Par défaut, l'orchestrateur utilise la branche `transport-baseline`. S'il est
lancé depuis un clone Git local de cette branche, il utilise d'abord les
installateurs et fichiers runtime de ce clone. Cela évite de dépendre de
téléchargements `raw.githubusercontent.com` pendant une installation depuis un
clone déjà à jour. Si le clone local est absent ou sur une autre branche, les
fichiers sont téléchargés en HTTPS avec reprise et nouvelle tentative.
Pour cibler une autre branche publiée, la sélection doit correspondre à la
branche du clone et des modules :

```bash
LOOPER_PI_SOURCE_BRANCH=Looper bash install-all.sh --repair
```

L'orchestrateur doit être lancé par le compte utilisateur normal, sans `sudo`.
Il demande l'authentification `sudo` une fois avant le premier installateur et
maintient l'autorisation pendant les longues compilations. Lancez-le depuis un
terminal interactif; si l'authentification échoue, aucune étape ne démarre.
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
menu ne propose que les fréquences vérifiées pour la capture et la lecture;
sans résultat en cache, seule la fréquence active reste disponible jusqu'à la
détection. Une détection explicite ou celle requise lors d'un changement de
carte peut interrompre momentanément JACK et les loops; elle ne couvre pas
nécessairement les fréquences non standard d'un matériel particulier. La source
physique ALSA sélectionnée est appliquée à chaud lorsque le pilote le permet et
est réappliquée au démarrage du service audio.

Les tailles de buffer proposées sont 64, 128, 256, 512, 1024 et 2048 frames;
16 et 32 frames sont exclus car ils provoquent des artefacts sur l'installation
visée. Ces valeurs ne sont pas détectées automatiquement selon la carte son.
La page estime la latence théorique JACK par sens avec
`buffer × périodes / fréquence`. Cette estimation ne comprend pas les délais
propres à l'interface, aux convertisseurs ou aux pilotes et n'est pas une
mesure de latence aller-retour. À l'application, JACK est redémarré et vérifié
pour confirmer que ses ports stéréo sont disponibles; en cas d'échec, le journal
du service est affiché. La page Settings applique automatiquement les
modifications : les changements JACK attendent une seconde après la dernière
modification, sont regroupés, puis appliqués en une seule opération. La page
affiche séparément les valeurs demandées, l'état de l'opération et la dernière
configuration confirmée. Les fréquences restent désactivées tant qu'elles
n'ont pas été détectées pour la carte sélectionnée; lors d'un changement de
carte, le backend les vérifie avant d'appliquer la configuration.

Le backend reçoit la configuration complète via `POST /audio/settings` (mêmes
champs que le formulaire, avec son jeton CSRF). Les requêtes rapprochées sont
regroupées pendant 500 ms. L'état de l'opération, dont les erreurs et la
confirmation après vérification, est consultable par `GET
/audio/settings/status`. Les changements de carte, fréquence, buffer ou
périodes redémarrent JACK de façon transactionnelle; les changements de source
ALSA sont appliqués à chaud lorsqu'ils sont vérifiables. Le monitoring direct
utilise son endpoint à chaud séparé. Le transport doit être arrêté avant toute
application nécessitant un redémarrage. L'endpoint historique `/apply` reste
disponible pour les clients existants, mais n'est plus utilisé par l'interface.

La case de monitoring direct contrôle les connexions stéréo JACK. Pour éviter
un chemin matériel parallèle sans latence, le service maintient à zéro le
contrôle ALSA `Monitor Playback Volume` lorsqu'il existe et mémorise son niveau
initial dans la configuration, sans le réactiver automatiquement. Les cartes
sans ce contrôle restent pilotées par les connexions JACK uniquement.
Le bouton « Redémarrer JACK » relance la configuration actuellement enregistrée
et vérifie la disponibilité de ses ports. Ces actions peuvent couper l'audio et
interrompre les loops.

La page affiche le compteur cumulatif des notifications XRUN natives reçues par
le client JACK du service transport, avec le retard signalé par la dernière
notification. Le bouton Réinitialiser remet seulement l'affichage à zéro; il ne
modifie pas le compteur natif. Les mentions XRUN suivies dans le journal de
`looper-pi-audio.service` restent affichées comme diagnostic séparé et ne sont
pas additionnées au nombre natif. Le compteur natif est en mémoire pendant
l'exécution du service transport et repart à zéro si ce service redémarre. La
disponibilité effective du callback et les messages du journal doivent encore
être validés sur le Raspberry Pi.

Le service web système s'exécute sous le compte de l'opérateur, sans privilèges
root, et reçoit uniquement `CAP_NET_BIND_SERVICE` pour écouter sur le port 80.
Il n'a pas d'authentification et est accessible sur le réseau local; gardez-le
sur un réseau de confiance et **ne redirigez pas le port 80 vers Internet**.
Le monitoring, les buffers stables et la latence doivent être testés avec
l'interface audio réelle.

## Transport JACK

En haut de la page, les commandes Play/Stop affichent la mesure et une timeline
qui suit les subdivisions BBT publiées par JACK. Pour un temps en lecture, la
page interroge la socket locale à 10 Hz; à l'arrêt, à 1 Hz. Les boutons et
changements de réglages utilisent le jeton CSRF de la page. Si JACK ou le
service transport n'est pas disponible, l'erreur est affichée au lieu d'un état
simulé.

Le bouton métronome de cette section active ou coupe les clics sans modifier le
transport. Le clic accentué (`MetronomeUp`) tombe sur le premier temps JACK de
chaque mesure; les autres temps utilisent `Metronome`. Le choix compact propose
les sons dont les WAV existent à la fréquence actuellement utilisée par JACK.
L'activation pendant la lecture prend effet au prochain temps BBT. À l'arrêt,
aucun nouveau clic n'est produit. Le métronome ne démarre ni ne redémarre JACK.
Le curseur de volume agit à chaud uniquement sur les sorties du métronome; son
gain va de 0 à 100 % sans modifier le timing ni le transport. Les changements
sont appliqués après une courte temporisation pendant le déplacement du curseur,
et le niveau ainsi que le son choisi sont conservés dans
`~/.config/looper-pi/transport.json`. L'activation du métronome reste volontairement
temporaire : elle est coupée au boot. Les anciennes configurations sans ces
champs utilisent `Ableton` et 100 % ; tempo et signature ne sont plus restaurés
depuis ce fichier.

Le service transport démarre avec JACK audio et ne dépend ni d'Hydrogen ni de
SooperLooper. Cette branche n'installe pas de service SooperLooper; si un
mécanisme externe en lance un, il ne doit dépendre que de JACK audio et ne doit
pas arrêter le transport lors de son arrêt. Les commandes du Drummer nécessitent
toujours la validation des interfaces réelles sur le Pi.

# Looper Pi

Looper Pi cible un **Raspberry Pi 4 avec 2 Go de RAM et Raspberry Pi OS Lite**.
L'installation modulaire prépare JACK2, le transport JACK, SooperLooper,
Hydrogen, MIDI Python et un configurateur audio web sur le réseau local.

## État actuel

Les installateurs, la page de configuration audio, les commandes de base du
transport JACK et les contrôles web de SooperLooper sont implémentés. Les
paquets disponibles sont vérifiés après installation et les scripts peuvent
être relancés. **L'ensemble n'a pas encore été validé sur le Raspberry Pi ni
avec l'interface audio réelle.** Hydrogen 1.2.2, ses sorties JACK et ses ports
MIDI ont été vérifiés sur le Pi cible; les mappings MIDI vers les actions internes
restent à apprendre et valider. Le helper OSC/Mido est disponible dans
`drummer/hydrogen.py`, sans envoi automatique de notes non mappées.

L'interface Web sert désormais son CSS et ses scripts depuis `web/static/`;
les routes GET de statut/santé sont isolées dans `web/routes/status_routes.py`.
La génération HTML et certaines routes POST restent dans `web/web.py`.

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
appliqués immédiatement. Le tempo est par défaut 120 BPM et la signature 4/4.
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

Un client JACK indépendant, `metronome.py`, produit les clics depuis le même
transport. Il ne s'enregistre pas comme timebase et ne lance ni n'arrête JACK.
Il interroge la position native JACK dans le callback audio, préalloue ses
formes d'onde et ses buffers de position, puis rend les accents et subdivisions
sans timer Python ni allocation dans la boucle temps réel. La page permet
d'activer/désactiver le métronome à chaud, de régler son volume, une à quatre
subdivisions par temps et l'accent du premier temps. Les réglages sont persistés
dans `~/.config/looper-pi/metronome.json`. Le client possède une sortie
stéréo propre vers `system:playback_1/2`; son échec ne prend pas le contrôle
du transport.
Deux profils originaux sont disponibles: Woodblock, par défaut, et Digital
Beep. Ils sont synthétisés hors callback, normalisés et réutilisés sur les
sorties stéréo; le profil choisi est persisté avec les autres réglages.
La socket Unix est créée dans `$XDG_RUNTIME_DIR/looper-pi-metronome.sock`
avec les permissions du compte opérateur. Le service utilisateur définit
explicitement `XDG_RUNTIME_DIR=/run/user/%U`; le web utilise le même chemin.
Le client distingue socket absente, connexion refusée, timeout et réponse
invalide, puis réessaie raisonnablement pendant un démarrage différé.

SooperLooper est installé depuis APT lorsqu'un paquet est disponible. Si la
distribution n'en fournit pas, l'installeur construit le paquet Debian
SooperLooper 1.7.8 depuis ses sources épinglées et vérifiées par SHA-256, avec
un seul job de compilation pour limiter la mémoire consommée. Le build adapte
les callbacks OSC du moteur, de `slconsole` et de l'interface graphique à
`liblo` 0.32+ (Trixie). Le service utilisateur démarre quatre loops stéréo
après détection des ports JACK stéréo (il ne lance pas SooperLooper tant que
JACK n'est pas prêt), puis connecte les ports communs à la capture et à la lecture
système. La page affiche leur état OSC, permet Rec, Play/reprise, Overdub,
Mute et Effacer, et règle le volume et le panoramique par loop. Play reprend
une loop muette en lecture continue; Effacer utilise `undo_all`, la commande
SooperLooper disponible. Le runner sélectionne JACK comme source de
synchronisation globale et active la synchronisation des quatre loops. La page
permet de changer la source, `sync`, `playback_sync` et quantize par loop
(off/cycle/8th/loop). Les commandes restent indépendantes de la commande Play/
Stop du transport; elles peuvent suivre les positions JACK selon les réglages
SooperLooper. Le service, les connexions audio et les réponses OSC restent à
vérifier sur le Pi.

À chaque démarrage du service, après réponse des ports JACK et de l'interface
OSC SooperLooper avec quatre loops, le runner applique puis relit le preset
standard : Multi, Loop Sync actif, JACK comme source et, sur chaque loop,
`sync`/`playback_sync` actifs, Quantize Cycle, Round/Relative Sync désactivés,
volume 100 % et pan centré. Les préférences Multi/Loop Sync/source et les
préférences de loop ne sont persistées qu'après confirmation OSC; une erreur
d'écriture ou un écart de relecture empêche le service de déclarer le preset
actif. Les modifications de l'utilisateur restent possibles pendant la
session et ce preset est réappliqué au prochain démarrage. L'état affiché par
la page provient des valeurs OSC réelles.

Quantize Cycle (`1`) suit la longueur du cycle SooperLooper; avec la politique
`Mesure JACK` existante, ce cycle est dérivé de la mesure JACK. Quantize 8th
(`2`) suit les frontières de croche; Quantize Loop (`3`) suit une longueur de
loop. Loop Sync dans Looper-Pi synchronise les quatre loops mais ne transforme
pas la première en maître de durée : Quantize Loop n'est pas une référence
garantie à une autre loop. Cycle est donc le meilleur ajustement aux frontières
de mesure avec JACK comme source si la politique `Mesure JACK` est sélectionnée;
un cycle personnalisé est conservé. C'est l'approximation retenue pour
l'utilisation RC-50-like demandée, pas une reproduction exacte d'un maître de
durée fondé sur la première phrase. Le comportement précis du RC-50 n'a pas
été indépendamment confirmé depuis le manuel téléchargeable, donc aucune
équivalence exacte n'est revendiquée.

Les paramètres natifs `mute_quantized` et `overdub_quantized` sont lus,
persistés et modifiables par loop. Le réglage global `eighth_per_cycle` possède
deux politiques: `Mesure JACK` calcule `2 × beats_per_bar`, tandis que
`Personnalisé` conserve la valeur choisie. Une modification de signature
pendante est appliquée à la mesure suivante sans écraser un cycle personnalisé.
Play utilise `trigger` pour une loop arrêtée, `mute_off` pour une loop muette,
`pause` pour une loop en pause et aucune commande pour une loop déjà active.
Record et Overdub conservent les commandes OSC natives et affichent `pending`
tant que SooperLooper attend une frontière de synchronisation.
Pendant `WaitStart`, Play mémorise la demande sans renvoyer `record`; dès que
SooperLooper confirme l'état Recording, le gestionnaire envoie une seule
commande `record` pour demander la fin quantifiée de la prise. Pendant
Recording, cette commande est envoyée immédiatement. Le backend confirme
WaitStop puis Playing par relecture OSC; il exige un BBT JACK roulant pour
borner l'attente. Si la transition ou son état ne peut pas être confirmé,
l'interface signale une récupération nécessaire sans renvoyer la commande.
Les autres transitions d'enregistrement, notamment Overdub, restent protégées.

La page propose les modes Single/Multi, Phrase Change Immediate/Loop End et
Loop Sync. Single garantit au plus une sortie de loop audible; Loop End reporte
un changement de phrase à la fin de la loop courante. Loop Sync est distinct de
Sync Source: il pilote la politique Looper Pi de synchronisation commune des
pistes, tandis que Sync Source choisit JACK, MIDI, le tempo interne ou une autre
loop.
En Single, les autres pistes audibles sont confirmées muettes avant Play, Rec ou
Overdub; le passage en Single conserve la piste active sélectionnée et mute les
autres. SooperLooper peut continuer à faire tourner une loop après son mute :
`playing` et `audible` sont donc distincts. Le statut OSC expose aussi `muted`
et `pending`; un mute ou un unmute en attente est traité comme potentiellement
audible pour préserver l'invariant, et un changement de mode n'est confirmé
qu'après lecture de l'état effectif. Les états OSC inconnus restent signalés
comme une audibilité indéterminée et bloquent une confirmation Single.
Le contrôle Loop Sync reflète la demande persistée; son indicateur séparé
confirme si les quatre valeurs Sync effectives correspondent à cette demande
ou aux préférences individuelles. Une transition en attente reçoit HTTP 202,
un conflit d'exécution HTTP 409 et un état nécessitant une récupération HTTP 503;
dans chaque cas, la réponse JSON conserve le statut détaillé.
Sélectionner une piste ne la démarre pas;
utiliser Play pour lancer sa lecture. En Multi, les pistes peuvent rester
actives ensemble et passer en Multi ne coupe pas les boucles. Les transitions
Loop End utilisent la position/cycle réelle de SooperLooper et sont protégées
contre les demandes concurrentes; les réglages sont persistés dans
`~/.config/looper-pi/sooperlooper.json`.

La durée des loops utilise les secondes lorsque `Sync` ou `Playback Sync`
n'est pas effectivement actif, lorsque la source est `Aucune`, ou lorsque
JACK ne fournit pas une phase fiable. Lorsque `Sync`, `Playback Sync`, une
source réelle, une durée entière en temps JACK et une phase JACK concordante
sont observés, la page affiche la durée en mesures/temps et la position relative
à la loop. `Quantize`, `Round` et `Relative Sync` restent visibles comme
réglages d'opération mais ne déclenchent pas seuls l'affichage musical.
Le diagnostic expose le tempo, la mesure, le temps, le tick, l'offset observé
entre la boucle et JACK et une dérive indicative; il ne présente pas une
synchronisation comme correcte lorsque la phase ne concorde pas.
La phase est confirmée à partir d'une référence observée pour chaque boucle:
une phase initiale non nulle est acceptée lorsqu'elle reste stable, tandis
qu'un changement de source, de tempo/signature, de transport ou de boucle
invalide la référence. La dérive est calculée sur une différence de phase
cyclique après une période d'observation minimale.

Le Stop de piste utilise la commande OSC SooperLooper `pause`, distincte de
Mute. Le gestionnaire `looper_mode_manager.py` centralise les transitions
Single/Multi et la sélection afin d'éviter les requêtes HTTP concurrentes.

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
| `install-transport.sh` | Installe `jack_transport`, le maître timebase, le client métronome indépendant et leurs services utilisateur |
| `install-looper.sh` | Installe SooperLooper depuis APT ou compile le paquet Debian épinglé; installe le service des quatre loops |
| `install-drummer.sh` | Hydrogen, ses données, `mido` et `python-rtmidi` |
| `install-web.sh` | Configurateur audio/transport/SooperLooper sur le port 80, service système non-root et Avahi |
| `install-all.sh` | Téléchargement, validation, cache, reprise et orchestration |

### Validation matérielle du métronome

Sur le Raspberry Pi, après installation depuis la branche `Looper`, vérifier :

1. `systemctl --user status looper-pi-transport.service looper-pi-metronome.service`
2. `jack_lsp` contient `LooperPiMetronome:out_1/2` et les connexions vers
   `system:playback_1/2`.
3. Dans la page Transport, démarrer JACK puis activer le métronome; vérifier
   l'accent, les subdivisions, les changements de tempo/signature et Stop/Play.
4. Enregistrer quatre loops, activer `Sync` et `Playback Sync`, puis comparer
   les offsets/dérives du diagnostic avec les positions SooperLooper et JACK.
5. Mesurer les XRuns et la latence sur le matériel réel; les tests automatisés
   ne valident pas la précision audio, la latence ou l'absence d'XRuns.

Sur le Raspberry Pi :

```bash
git clone https://github.com/bevibes-ESP32/Looper-Pi.git
cd Looper-Pi
bash install-all.sh
```

Par défaut, les installateurs et runtimes sont téléchargés depuis la branche
GitHub `main` en HTTPS. Pour déployer une autre branche publiée, définissez la
même branche pour l'orchestrateur et ses modules; par exemple :

```bash
LOOPER_PI_SOURCE_BRANCH=Looper bash install-all.sh --repair
```

Le Raspberry Pi doit d'abord avoir cette branche en local (`git fetch origin`
puis `git switch --track origin/Looper`, ou `git switch Looper` si elle existe
déjà). `--repair` télécharge alors les modules et runtimes depuis cette branche.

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
du service est affiché. Après une application réussie, la page redirige vers une
requête GET afin qu'un rafraîchissement ne répète pas le redémarrage de JACK.
À l'ouverture de la page, aucune détection ALSA n'est lancée: elle reste
explicite via le bouton « Détecter les fréquences » et demande confirmation
avant toute interruption possible de JACK. Les opérations Web qui sondent,
redémarrent ou appliquent la configuration audio utilisent un verrou commun.
La stabilité reste à tester avec l'interface réelle.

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

## Transport JACK

En haut de la page, les commandes Play/Stop affichent la mesure et une timeline
qui suit les subdivisions BBT publiées par JACK. Pour un temps en lecture, la
page interroge la socket locale à 10 Hz; à l'arrêt, à 1 Hz. Les boutons et
changements de réglages utilisent le jeton CSRF de la page. Si JACK ou le
service transport n'est pas disponible, l'erreur est affichée au lieu d'un état
simulé.

Le service transport démarre avec JACK audio et ne dépend ni d'Hydrogen ni de
SooperLooper. Le service SooperLooper dépend uniquement de JACK audio; son
arrêt ne commande pas le transport. Les contrôles OSC sont disponibles dans
leur section dédiée et restent indépendants du transport. Les commandes du
Drummer nécessitent toujours la validation des interfaces réelles sur le Pi.

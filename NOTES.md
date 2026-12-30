# Looper Pi - exigences et état de reprise

## Objectif

Créer un looper autonome destiné à un
Raspberry Pi 4 avec 2 Go de RAM et Raspberry Pi OS Lite. Le système combine
JACK2, le transport JACK, SooperLooper, Hydrogen, MIDI sous Python et une
interface web locale.

Ce fichier décrit le comportement cible et distingue les composants déjà
implémentés de ceux qui restent à vérifier sur l'appareil cible.

## État actuel

- `install-all.sh` télécharge, valide, met en cache et orchestre les modules,
  avec reprise et option `--repair`.
- Les modules `install-server.sh`, `install-audio.sh`,
  `install-transport.sh`, `install-looper.sh`, `install-drummer.sh` et
  `install-web.sh` sont implémentés et relançables.
- L'audio comprend un configurateur web local, le démarrage de JACK depuis la
  configuration utilisateur et une unité systemd utilisateur.
- Le configurateur propose une carte ALSA commune à la capture/lecture, la
  source physique énumérée par le pilote, fréquence, buffer/periods et
  monitoring direct. Capture et lecture sont toujours stéréo; la case contrôle
  les connexions capture->lecture JACK. Pour éviter un chemin parallèle sans
  latence, le service maintient à zéro `Monitor Playback Volume` si la carte
  l'expose et mémorise son niveau initial dans la configuration, sans le
  réactiver automatiquement. Les cartes sans ce contrôle restent pilotées par
  JACK uniquement. Enregistrer les réglages ou utiliser le bouton de
  redémarrage relance le service audio. La source sélectionnée est réappliquée
  à chaque démarrage du service. Il écoute
  sur le port 80 via un service système exécuté sous le compte de l'opérateur
  avec uniquement `CAP_NET_BIND_SERVICE`.
- Les menus de cartes utilisent les noms de fabricant/modèle udev quand ils
  existent, avec un repli sur la description ALSA; les identifiants `hw:` ne
  sont pas affichés comme libellés.
- Les tailles de buffer proposées sont une liste fixe (64, 128, 256, 512, 1024
  et 2048 frames); 16 et 32 sont exclus après les artefacts constatés. Elles ne
  sont pas détectées selon la carte. La latence théorique affichée est
  `buffer × périodes / fréquence` par sens; elle ne mesure pas la latence
  matérielle ni l'aller-retour. Après application ou redémarrage manuel, le
  configurateur vérifie les ports stéréo et affiche le journal du service en
  cas d'échec. La stabilité reste à tester sur l'appareil cible.
- La page affiche le compteur cumulatif des notifications XRUN natives reçues
  par le client JACK du service transport. La remise à zéro de l'interface est
  visuelle et ne modifie pas ce compteur. Le suivi des mentions XRUN dans le
  journal utilisateur de `looper-pi-audio.service` reste un diagnostic séparé
  et n'est pas additionné au compteur natif. Le compteur natif est en mémoire
  pendant l'exécution du service transport; le journal, le binding et les
  notifications restent à vérifier sur le Raspberry Pi.
- Les fréquences normalisées sont testées via ALSA en stéréo sur la carte
  commune sélectionnée; seules les fréquences acceptées par capture et lecture
  sont proposées. La sonde suspend brièvement JACK lorsqu'il tourne et le
  relance avec les réglages existants. Les fréquences non standard ne font pas
  partie des valeurs sondées.
- Le transport dispose maintenant d'un maître timebase JACK persistant et d'une
  socket Unix locale; la page audio propose Play/Stop, mesure, subdivisions,
  tempo (120 BPM par défaut) et signatures rythmiques (4/4 par défaut). Play
  repart de la frame zéro. Les changements de tempo/signature en lecture sont
  appliqués à la mesure suivante; à l'arrêt, ils sont appliqués immédiatement.
  Le service transport dépend de JACK audio uniquement et ne pilote ni ne
  redémarre Hydrogen ou SooperLooper. Pour les signatures autres que /4, le
  BPM désigne l'unité de note du dénominateur JACK (par exemple une croche en
  6/8).
- Le callback du maître timebase reste Python dans le cycle JACK, mais les
  accès à `jack_position_t` passent directement par libjack avec l'alignement
  natif de l'architecture; le layout CFFI compacté de `python3-jack-client`
  est incompatible avec JACK sur ARM. Le GIL/ramasse-miettes Python ne garantit
  pas le temps réel; l'absence de XRUN doit être mesurée sur le Pi aux buffers
  utilisés. L'interface et les commandes transport restent à valider sur
  matériel.
- L'interface web contrôle quatre pistes d'un moteur SooperLooper existant
  via OSC natif sur `127.0.0.1:9951`. Elle vérifie la version, le nombre de
  pistes et les états retournés; si le moteur est absent ou incompatible,
  elle désactive les boutons et affiche l'erreur. `install-looper.sh` installe
  le binaire, mais ne lance ni ne gère un service SooperLooper.
- Les appuis courts utilisent `record`, `overdub`, `mute_on` et `mute_off`.
  Les appuis longs du bouton principal alternent `undo`/`redo` localement sans
  prétendre connaître leur disponibilité; une source OSC externe peut
  désynchroniser cette alternance. Le bouton secondaire long envoie `undo_all`,
  commande réversible par REDO dans SooperLooper 1.7.8, et non un effacement
  permanent.
- Avant REC, l'interface valide le BBT et l'état JACK; elle appelle `play`
  uniquement si le transport est arrêté et attend `rolling` avant d'envoyer
  REC. SINGLE conserve une seule piste audible et une seule opération
  REC/OVERDUB; les autres pistes audibles sont mutées par `mute_on` sans
  interrompre leur lecture interne. Lors du passage MULTI vers SINGLE, la
  piste engagée unique est conservée, sinon la piste audible au plus petit
  index; l'état OSC doit confirmer les mutes avant validation du mode. En
  MULTI, chaque piste reste indépendante et aucune action ne mute les autres.
  Une erreur ou un timeout ne valide pas le changement et ne restaure pas
  automatiquement les mutes déjà appliqués. Le premier statut OSC initialise
  SINGLE par réconciliation; les états incomplets ou les transitions qui
  dépassent le délai produisent une erreur explicite. Les clients OSC/MIDI
  externes peuvent contourner l'arbitrage, qui n'est pas atomique face à eux.
- Hydrogen est installé, mais ses services, commandes MIDI du Drummer et sa
  synchronisation réelle au transport ne sont pas implémentés ni validés. Les
  ports et commandes MIDI Hydrogen doivent être vérifiés sur la cible avant
  tout mapping.
- Aucun résultat d'installation ou de test sur Raspberry Pi matériel n'est
  revendiqué depuis le poste de développement.

## Comportement souhaité

- JACK2 fournit l'audio et constitue l'unique référence de tempo et de
  position musicale.
- `jack_transport` permet de démarrer et d'arrêter le transport et de suivre
  tempo, temps et mesure. Il doit fonctionner indépendamment du Drummer et des
  loops.
- SooperLooper suit le transport JACK pour enregistrer et lire les loops.
  Prévoir quatre loops indépendantes pour la première version, avec les actions
  réellement prises en charge par la version installée.
- Hydrogen fournit le Drummer et suit le même tempo et la même position JACK.
  Démarrer le transport ne doit pas démarrer Hydrogen. Le bouton Play du
  Drummer doit le faire rejoindre à une limite de mesure définie, lorsque le
  transport tourne déjà.
- Arrêter, mettre en sourdine ou redémarrer le Drummer ne doit pas arrêter le
  transport JACK ni SooperLooper. La fin d'un morceau Hydrogen ne doit pas
  arrêter le transport; le mode de lecture en boucle doit être configuré et
  vérifié sur l'appareil cible.
- L'interface web locale permet de voir l'état et de contrôler séparément
  transport, loops et Drummer, notamment Play/Stop du transport et les
  commandes Drummer. Les erreurs et les états arrêtés doivent être explicites.
- Utiliser `mido` et `python-rtmidi` pour les entrées/sorties MIDI et le chemin
  de commande du Drummer. Vérifier les ports et les commandes MIDI réellement
  disponibles dans Hydrogen avant d'arrêter les mappings. Ne pas inventer de
  protocole ni masquer un échec MIDI.
- Priorité à la stabilité audio et à une latence faible sur le Pi 4 2 Go.
  Configurer les permissions temps réel et JACK2 de façon ciblée, mesurer et
  documenter les réglages effectifs; ne pas appliquer d'optimisations risquées
  ou non mesurées.
- Séparer les services systemd. Une défaillance du Drummer ou du web ne doit
  pas arrêter le transport ou les loops. Le transport ne doit pas dépendre de
  l'état de lecture d'Hydrogen.
- La cible réseau par défaut est l'accès local. Ne pas exposer l'interface à
  Internet ni désactiver largement les protections du système.

## Installation modulaire

`install-all.sh` est l'orchestrateur d'amorçage. Il télécharge/valide les
installateurs thématiques depuis la source du projet puis les exécute dans
l'ordre de dépendance, avec journalisation, erreurs visibles et reprise sûre.
Les composants prévus sont :

1. `install-server.sh` : validation OS/matériel et prérequis communs.
2. `install-audio.sh` : JACK2, permissions audio temps réel ciblées, runtime
   de configuration et unité audio utilisateur. Les réglages de périphérique
   sont choisis dans le configurateur web, pas supposés par l'installeur.
3. `install-transport.sh` : installe/vérifie `jack_transport` et
   `python3-jack-client`, déploie le maître timebase persistant et son service
   utilisateur, indépendant des services Drummer/loops.
4. `install-looper.sh` : SooperLooper depuis APT ou paquet Debian source
   épinglé et vérifié par SHA-256 lorsqu’aucun paquet n’est disponible. Le
   build adapte les callbacks OSC du moteur et des clients pour liblo 0.32+.
5. `install-drummer.sh` : Hydrogen, `hydrogen-data`, `mido` et
   `python-rtmidi`; aucun mapping ni service Drummer n'est inventé.
6. `install-web.sh` : configurateur audio, commandes transport et commandes
   OSC SooperLooper sur le port 80, unité système non-root à capacité de bind
   minimale et Avahi.

Chaque module doit pouvoir être relancé sans dupliquer ou endommager une
installation. `install-all.sh` ne doit pas redémarrer le Pi automatiquement :
il doit expliquer les étapes manuelles requises et attendre le choix de
l'utilisateur. Détecter Raspberry Pi OS et le matériel visés; arrêter avec un
diagnostic clair si l'environnement n'est pas pris en charge.

`install-all.sh` réutilise les modules du clone correspondant à la branche
demandée, ou les télécharge depuis GitHub en HTTPS si aucun checkout
correspondant n'est disponible. Il valide les fichiers (non vides, shebang et
syntaxe Bash), les met en cache et reprend après la dernière étape réussie.
`--only install-audio.sh` permet d'exécuter
uniquement cette étape sans marquer les étapes précédentes comme terminées.
Le mode complet installe les paquets et le configurateur indiqués ci-dessus,
mais ne lance pas de moteur/service SooperLooper. Les contrôles OSC ne sont
actifs que si un moteur compatible est déjà démarré; l'intégration et son
comportement audio restent à valider sur le Raspberry Pi.

L'option `--repair` retélécharge et valide tous les modules, réinitialise le
point de reprise seulement après validation, puis relance chaque installateur
dans l'ordre. Elle ne désinstalle pas les composants au préalable. Si le
téléchargement échoue, l'ancien point de reprise reste disponible.
La branche par défaut est `transport-baseline`. Quand `install-all.sh` est
lancé depuis un clone local de cette branche, les modules et runtimes sont
lus depuis le clone, et le cache est associé à la branche, au commit et à
l'empreinte des scripts d'installation locaux. Si le
clone local ne correspond pas à la branche demandée, l'orchestrateur utilise
les téléchargements HTTPS avec reprise. `LOOPER_PI_SOURCE_BRANCH` permet de
sélectionner une autre branche, à condition que le clone local soit aussi sur
cette branche.

L'orchestrateur authentifie `sudo` avant la première étape et renouvelle
l'autorisation pendant les opérations longues; il doit être lancé depuis un
terminal interactif. Les installateurs restent exécutés par l'utilisateur
normal, jamais comme root.

Un module qui a terminé ses changements mais exige une déconnexion/reconnexion
ou un redémarrage manuel peut renvoyer le code de sortie `75`. L'orchestrateur
enregistre alors l'étape comme terminée, s'arrête sans redémarrer le Pi et
reprend après cette étape à la prochaine exécution.

## Contraintes de développement

- Valider chaque comportement sur Raspberry Pi OS Lite et le matériel audio
  réel avant de le déclarer fonctionnel.
- Tester séparément la relation transport/SooperLooper et transport/Hydrogen,
  y compris la fin du morceau Hydrogen, le mute et l'arrêt du Drummer.
- Ne pas réintroduire automatiquement les anciennes fonctions, mappings MIDI,
  BLE, UX1 ou réglages d'interface qui ne font pas partie des exigences
  validées.
- Mettre à jour `README.md` quand les commandes, les étapes d'installation ou
  le comportement changent.


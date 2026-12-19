# Looper Pi - exigences de reprise

## Objectif

Créer un looper autonome destiné à un
Raspberry Pi 4 avec 2 Go de RAM et Raspberry Pi OS Lite. Le système combine
JACK2, le transport JACK, SooperLooper, Hydrogen, MIDI sous Python et une
interface web locale.

Ce fichier décrit le comportement cible, pas l'état d'une implémentation
fonctionnelle. Le code et les installateurs actuels sont des squelettes vides.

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

`install-all.sh` sera l'orchestrateur d'amorçage. Il téléchargera/validera les
installateurs thématiques depuis la source du projet puis les exécutera dans
l'ordre de dépendance, avec journalisation, erreurs visibles et reprise sûre.
Les composants prévus sont :

1. `install-server.sh` : prérequis OS, paquets communs, compte et permissions
   nécessaires, configuration système limitée au strict nécessaire.
2. `install-audio.sh` : JACK2 et permissions audio temps réel ciblées. Cette
   étape ne choisit pas de périphérique ni de paramètres de latence sans
   connaître et mesurer le matériel.
3. `install-transport.sh` : lancement et service `jack_transport`.
4. `install-looper.sh` : SooperLooper, connexions audio JACK et service.
5. `install-drummer.sh` : Hydrogen, données de batterie nécessaires,
   `mido`, `python-rtmidi` et service Drummer.
6. `install-web.sh` : backend, interface web et service web.

Chaque module doit pouvoir être relancé sans dupliquer ou endommager une
installation. `install-all.sh` ne doit pas redémarrer le Pi automatiquement :
il doit expliquer les étapes manuelles requises et attendre le choix de
l'utilisateur. Détecter Raspberry Pi OS et le matériel visés; arrêter avec un
diagnostic clair si l'environnement n'est pas pris en charge.

`install-all.sh` télécharge les modules depuis GitHub en HTTPS, les valide
(fichier Bash non vide, shebang et syntaxe), les met en cache et reprend après
la dernière étape réussie. Pendant le développement, `--only install-audio`
permet d'exécuter uniquement cette étape sans marquer les étapes précédentes
comme terminées. Tant que les autres modules ne sont pas implémentés, le mode
complet s'arrête explicitement au précontrôle et ne prétend pas avoir installé
le projet.

L'option `--repair` retélécharge et valide tous les modules, réinitialise le
point de reprise seulement après validation, puis relance chaque installateur
dans l'ordre. Elle ne désinstalle pas les composants au préalable. Si le
téléchargement échoue, l'ancien point de reprise reste disponible.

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


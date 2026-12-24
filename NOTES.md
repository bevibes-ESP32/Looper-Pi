J'ai notamment étudié :

* `web/web.py` : serveur HTTP, API, génération HTML et JavaScript.

* `audio/audio_settings.py` : configuration ALSA et JACK.

* `audio/run_audio.py` : démarrage et configuration du moteur audio.

* `audio/transport_client.py` et `transport_protocol.py`.

* `audio/transport_coordinator.py` : service de transport.

* `audio/sooperlooper_control.py` : communication OSC.

* `audio/run_sooperlooper.py` : démarrage et routage du looper.

* Les unités systemd et les tests associés.

Mon verdict : l'interface est déjà fonctionnelle et relativement bien structurée dans ses échanges avec les services, mais j'ai identifié un problème de conception important dans le cycle de vie audio, ainsi que plusieurs améliorations nécessaires avant de considérer l'ensemble comme robuste.

### 1\. Architecture actuelle

Voici comment les différents composants communiquent.

Navigateur Web

HTML · CSS · JavaScript · Fetch API

HTTP · JSON · formulaires

web/web.py

ThreadingHTTPServer · API REST · validation · CSRF

Audio

audio_settings.py

systemd

run_audio.py

JACK

Transport

transport_client.py

Socket Unix

transport_coordinator.py

Looper

sooperlooper_control.py

OSC / UDP

SooperLooper

JACK2 — moteur audio central

POD Studio UX1 · capture · lecture · routage

Cette architecture possède une qualité fondamentale : le navigateur ne pilote pas directement JACK ou SooperLooper.

Il passe par des interfaces Python intermédiaires qui valident les commandes.

C'est une bonne décision. Elle permettra notamment de faire évoluer l'interface sans réécrire les moteurs audio.

Cependant, les trois sous-systèmes ne sont pas encore suffisamment coordonnés dans leurs opérations de démarrage, d'arrêt et de redémarrage.

### 2\. Problème critique : la simple ouverture de l'interface peut interrompre l'audio

P0 — À corriger en priorité

C'est la découverte la plus importante de cette revue.

Dans `web/web.py`, la fonction JavaScript `detectSampleRates()` est appelée automatiquement lorsque la page se charge :

```javascript
if (audioCard.value) {
    updateInputSources();
    detectSampleRates();
}
```

Cette fonction envoie une requête POST vers :

```text
/sample-rates
```

Le serveur appelle ensuite :

```python
detect_common_sample_rates(...)
```

Lorsque les fréquences ne sont pas présentes dans le cache, cette fonction :

* Vérifie si JACK fonctionne.

* Arrête `looper-pi-audio.service`.

* Effectue les tests ALSA de capture et de lecture.

* Redémarre le service audio.

* Attend le retour des ports JACK.

Or les services transport et SooperLooper possèdent des dépendances `PartOf=looper-pi-audio.service`.

Cela signifie que leur cycle de vie suit également celui du service audio.

Scénario problématique actuel

* Tu joues avec le looper.

* Tu ouvres l'interface Web depuis ton téléphone.

* Le cache des fréquences est vide ou expiré.

* Le serveur arrête JACK pour sonder ALSA.

* Le transport et SooperLooper sont arrêtés par propagation systemd.

* JACK redémarre, puis les services dépendants sont relancés.

Interruption audio non souhaitée

Les loops non sauvegardées risquent également d'être perdues : le lancement de SooperLooper ne configure pas de mécanisme de sauvegarde et de restauration de session.

Le code prévient que la détection peut interrompre l'audio, mais ce n'est pas suffisant : l'opération est déclenchée automatiquement, sans intervention de l'utilisateur.

### Ma correction recommandée

Je modifierais le fonctionnement de cette manière :

* Ne jamais arrêter JACK automatiquement à l'ouverture de la page.

* Ne jamais effectuer de sondage ALSA silencieusement lors du chargement.

* Afficher les fréquences déjà connues.

* Ajouter un bouton explicite « Détecter les fréquences ».

* Si JACK fonctionne, demander confirmation avant toute opération nécessitant son arrêt.

* Afficher clairement que les loops peuvent être interrompues.

* Empêcher toute opération audio concurrente pendant le sondage.

C'est une correction que je considère indispensable.

### 3\. Gestion du moteur audio et des réglages

Fichier principal : `web/web.py`

Le configurateur propose actuellement :

* Détection des cartes ALSA.

* Identification des modèles via udev.

* Sélection de la source physique.

* Fréquence d'échantillonnage.

* Taille du buffer.

* Nombre de périodes.

* Monitoring logiciel.

* Estimation de latence.

La communication avec `audio_settings.py` est plutôt propre.

### Ce qui est bien réalisé

La validation des paramètres n'est pas laissée au navigateur.

Le serveur vérifie notamment :

* Que la carte est réellement disponible.

* Que la carte possède entrée et sortie.

* Que la fréquence est prise en charge.

* Que les buffers appartiennent aux valeurs autorisées.

* Que la source physique correspond à un contrôle ALSA existant.

L'enregistrement utilise également une écriture temporaire suivie d'un remplacement atomique du fichier JSON.

C'est une bonne pratique.

### Problème : absence de verrou global sur les opérations audio

Il existe `AUDIO_PROBE_LOCK`, qui protège les opérations de détection des fréquences.

Mais il ne protège pas toutes les opérations susceptibles de modifier le moteur :

* `/sample-rates`

* `/jack/restart`

* `/apply`

Le serveur utilise `ThreadingHTTPServer`, donc plusieurs requêtes peuvent être traitées simultanément.

On peut ainsi imaginer deux actions concurrentes :

* Une détection arrête JACK.

* Une autre requête demande son redémarrage.

* Une troisième applique de nouveaux réglages.

Les résultats peuvent devenir imprévisibles.

### Ma recommandation

Créer un gestionnaire centralisé du cycle de vie audio :

```python
class AudioLifecycleManager:
    def probe_sample_rates(self):
        ...

    def apply_settings(self, settings):
        ...

    def restart_audio(self):
        ...

    def get_status(self):
        ...
```

Toutes les opérations modifiant JACK passent par ce gestionnaire et un verrou commun.

L'intérêt est de ne plus avoir plusieurs parties de `web.py` capables de manipuler indépendamment le service audio.

### 4\. Interface du transport JACK

Fichiers :

* `web/web.py`

* `audio/transport_client.py`

* `audio/transport_protocol.py`

* `audio/transport_coordinator.py`

C'est une des parties les mieux conçues.

### Fonctionnement actuel

Le navigateur interroge :

```text
GET /transport/status
```

Le serveur Python utilise ensuite :

```python
request_transport("status")
```

Le client communique avec le service transport par une socket Unix :

```text
/run/user/UID/looper-pi-transport.sock
```

Les commandes sont :

* `play`

* `stop`

* `set_settings`

* `status`

Le transport fonctionne indépendamment de l'interface Web.

C'est exactement ce que je souhaite conserver.

### Points positifs

* Communication locale par socket Unix.

* Réponses JSON structurées.

* Validation du tempo et des signatures.

* Délais d'attente.

* Taille maximale des réponses.

* Retour d'erreurs explicite.

* Actualisation automatique de la position.

* Rafraîchissement plus fréquent pendant la lecture.

Le navigateur actualise la position toutes les 100 ms pendant la lecture et toutes les secondes à l'arrêt.

C'est cohérent pour une timeline.

### Problème 1 : commandes simultanées

Dans le JavaScript, `sendCommand()` désactive Play et Stop, mais pas les champs Tempo et Signature.

Les deux événements `change` peuvent donc déclencher plusieurs requêtes simultanément.

Cela peut produire :

* Des commandes qui arrivent dans un ordre différent de celui des modifications.

* Un affichage temporairement incohérent.

* Une réponse correspondant à une ancienne valeur alors qu'une nouvelle commande est déjà partie.

Je recommande une file de commandes avec sérialisation des modifications de paramètres, accompagnée d'un debounce léger.

### Problème 2 : état du moteur pas suffisamment centralisé

L'interface sait si le transport répond, mais ne dispose pas d'une vue globale de la santé des services.

Il faudrait distinguer :

| Service      | Informations à afficher              |
| ------------ | ------------------------------------ |
| JACK         | Actif, arrêté, erreur                |
| Transport    | Connecté, maître timebase disponible |
| SooperLooper | Actif, nombre de loops               |
| Web          | Connecté, fonctionnement normal      |

Actuellement, le statut JACK est essentiellement lu lors de la génération de la page. Il n'est pas actualisé en permanence comme celui du transport.

### Amélioration proposée

Créer un endpoint :

```text
GET /system/status
```

Il retournerait un état global des services, sans démarrer de nouveau client JACK ni perturber le moteur audio.

Cela donnerait à l'interface une véritable supervision du système.

### 5\. Interface SooperLooper

C'est le deuxième grand chantier.

Fichiers :

* `web/web.py`

* `audio/sooperlooper_control.py`

* `audio/run_sooperlooper.py`

### Fonctionnement actuel

L'interface interroge :

```text
GET /sooperlooper/status
```

Le serveur utilise :

```python
SooperLooperClient().status()
```

Le module Python :

* Ouvre une socket UDP locale.

* Envoie un ping OSC.

* Récupère la version de SooperLooper.

* Récupère le nombre de boucles.

* Interroge huit paramètres pour chaque loop.

* Reconstruit un état exploitable par le navigateur.

C'est une bonne abstraction.

Commandes actuellement disponibles

Rec

Enregistrement

Play

Reprise / démutage

Overdub

Superposition

Mute

Silence

Effacer

undo_all

Volume

0 à 100 % pour pouvoir augmenter le volume d'une boucle supérieure au volume d'enregistrement 

Panoramique

Gauche / droite

Position

Progression de lecture

Quatre loops indépendantes, chacune disposant de ses propres contrôles.

### Ce que j'apprécie

La séparation entre la communication OSC et la logique Web est excellente.

Le module `sooperlooper_control.py` :

* Encode et décode les messages OSC.

* Vérifie les valeurs numériques.

* Contrôle les indices des loops.

* Vérifie les réponses du moteur.

* Gère les délais d'attente.

* Évite de considérer une réponse OSC malformée comme valide.

Les tests utilisent même un faux serveur SooperLooper pour vérifier les échanges.

C'est une bonne approche pour tester sans avoir constamment le Raspberry Pi sous la main.

### Problème 1 : Play n'est pas réellement une commande Play

Dans `web.py`, on trouve :

```python
"play": "mute_off"
```

La commande appelée est donc `mute_off`.

Elle permet de reprendre une loop muette, mais ce n'est pas une commande générique de démarrage de lecture.

Je recommande de clarifier cette distinction dans l'interface.

Il faudrait notamment vérifier les comportements lorsque la loop est :

* Arrêtée.

* Muette.

* En lecture.

* En attente d'une action quantifiée.

### Problème 2 : Effacer utilise undo_all

Le code associe :

```python
"clear": "undo_all"
```

Ce n'est pas suffisamment explicite pour une fonction présentée comme « Effacer ».

Il faut vérifier précisément le comportement de `undo_all` sur SooperLooper 1.7.8 : annuler toutes les opérations n'est pas nécessairement équivalent à réinitialiser complètement une loop.

Je recommande de distinguer visuellement :

* Undo.

* Redo.

* Clear / Reset.

Et de ne pas annoncer un effacement complet tant que son comportement n'est pas validé.

### Problème 3 : accusé de réception des commandes

Le client OSC envoie les commandes `hit` et `set`, mais ne reçoit pas de confirmation de leur exécution.

Le serveur Web retourne ensuite :

```json
{
  "status": "sent",
  "message": "Commande envoyée à SooperLooper."
}
```

Ce retour signifie que le paquet OSC a été envoyé, pas que le moteur a nécessairement exécuté l'action.

Le navigateur actualise ensuite l'état, ce qui est une bonne chose, mais il faudrait aller plus loin.

Je propose deux niveaux de confirmation :

* Commande transmise.

* Changement d'état effectivement observé.

Cela évitera notamment de présenter une commande comme réussie si le moteur ne l'a pas exécutée.

### Problème 4 : commandes simultanées entre les loops

Le JavaScript possède un verrou `busy` global.

C'est une bonne protection contre les commandes concurrentes, mais il ne désactive que le contrôle utilisé.

Les autres boutons restent visuellement disponibles. Si l'utilisateur clique dessus pendant une commande, la nouvelle action est simplement ignorée.

Je préfère :

* Désactiver les commandes concernées pendant l'opération.

* Afficher un état de traitement.

* Réactiver les commandes après confirmation.

* Conserver une actualisation d'état indépendante.

### 6\. Monitoring des XRUN

Cette fonctionnalité est intéressante et plutôt bien pensée.

Le module `XrunCounter` utilise :

```bash
journalctl --user \
  --unit=looper-pi-audio.service \
  --follow \
  --lines=0
```

Il suit les messages du journal JACK sans créer un client audio supplémentaire.

L'interface actualise le compteur toutes les cinq secondes lorsque la page est visible.

### Limites actuelles

Le compteur :

* Commence au démarrage du serveur Web.

* Est réinitialisé au redémarrage du serveur.

* Compte les messages identifiés par une expression régulière.

* Ne constitue pas un compteur matériel indépendant.

Je conserverais cette implémentation, mais j'ajouterais :

* Une distinction entre XRUN de démarrage et XRUN en fonctionnement.

* Une indication de la dernière occurrence.

* Un historique des dernières erreurs.

* Une corrélation avec la taille du buffer et la fréquence utilisées.

Cela permettra d'évaluer réellement la stabilité du système sur le Pi 4.

### 7\. Sécurité et robustesse du serveur Web

Le serveur écoute sur :

```python
WEB_HOST = "0.0.0.0"
WEB_PORT = 80
```

Il est donc accessible sur le réseau.

### Points positifs

J'ai relevé plusieurs protections :

* Limitation de la taille des POST.

* Vérification d'un jeton CSRF.

* Comparaison sécurisée des jetons.

* Cookie HttpOnly.

* SameSite Strict.

* Content Security Policy avec nonce.

* Échappement HTML des messages d'erreur.

* Exécution du serveur sous un compte utilisateur non-root.

* Capacité système limitée à `CAP_NET_BIND_SERVICE`.

C'est un travail sérieux pour une application locale.

### Ce que je modifierais




Pour un instrument autonome, je recommande à terme :

* Une politique de sécurité documentée pour les commandes destructrices.

Je conserverais le fonctionnement hors ligne et sans dépendance à un service cloud.

### 8\. Organisation du code Web : une refonte serait utile

C'est un problème de maintenabilité plus que de fonctionnement.

`web/web.py` fait environ 75 Ko et 1 850 lignes.

Il regroupe actuellement :

* Le serveur HTTP.

* La gestion des routes.

* La validation des formulaires.

* La supervision des XRUN.

* Les commandes JACK.

* Le contrôle SooperLooper.

* Le transport.

* La génération HTML.

* Le CSS.

* Trois blocs JavaScript importants.

Cela devient difficile à maintenir.

Je recommande cette organisation :

Architecture Web cible

web/

Point d'entrée HTTP

`app.py`

routes/

audio.py

transport.py

looper.py

system.py

services/

audio_manager.py

status_manager.py

xrun_monitor.py

templates/

index.html

components/

static/

css/

js/

Je ne propose pas de changer de framework.

Le serveur HTTP Python actuel est suffisant pour notre Raspberry Pi. Il n'est pas nécessaire d'introduire Flask, Django ou Node.js uniquement pour mieux organiser le code.

Il suffit de séparer les responsabilités.

### 9\. Couverture des tests

J'ai également examiné les tests existants.

| Domaine                          | Couverture constatée           |
| -------------------------------- | ------------------------------ |
| Configuration audio              | Tests unitaires                |
| Détection ALSA                   | Tests simulés                  |
| Transport                        | Tests unitaires et socket      |
| OSC SooperLooper                 | Serveur simulé                 |
| Routes Web                       | Tests HTTP                     |
| Installation                     | Tests des scripts              |
| JavaScript navigateur            | Pas de tests dédiés identifiés |
| Concurrence des opérations audio | À développer                   |
| Tests sur matériel réel          | Non validés                    |

Il faut reconnaître que le projet possède déjà de vrais tests d'intégration simulés.

Je ne repartirais donc pas de zéro.

En revanche, je créerais une suite spécifique aux interactions Web.

Quelques scénarios indispensables :

* Ouverture de la page avec JACK actif : aucun redémarrage.

* Ouverture de la page avec SooperLooper actif : aucune interruption.

* Détection des fréquences avec confirmation.

* Deux requêtes simultanées de redémarrage : une seule opération exécutée.

* Modification rapide du tempo : seule la dernière valeur demandée est appliquée.

* Perte de connexion OSC : commandes désactivées et diagnostic affiché.

* Arrêt de JACK : mise à jour cohérente de tous les statuts.

* Redémarrage de JACK : retour confirmé de tous les services dépendants.

### 10\. Plan de correction recommandé

Voici l'ordre dans lequel je travaillerais.

### Priorités de développement

Phase 1 — Sécurité opérationnelle

P0

* Supprimer le sondage ALSA automatique à l'ouverture.

* Ajouter une confirmation avant arrêt de JACK.

* Centraliser les opérations audio dans AudioLifecycleManager.

* Empêcher les opérations concurrentes.

* Clarifier les risques de perte des loops.

Phase 2 — Fiabilité des interactions

P1

* Sérialiser les commandes transport.

* Clarifier Play, Mute, Undo et Clear.

* Ajouter la confirmation d'exécution OSC.

* Désactiver correctement les commandes indisponibles.

* Créer un endpoint de supervision global.

Phase 3 — Refactorisation

P2

* Séparer les routes HTTP.

* Extraire le HTML et le JavaScript.

* Créer les gestionnaires de services.

* Uniformiser les réponses JSON.

* Ajouter des tests JavaScript et de concurrence.

Phase 4 — Évolution de l'interface

P3

* Supervision audio complète.

* Meilleure visualisation des quatre loops.

* Indicateurs de synchronisation.

* Historique des erreurs et XRUN.

* Préparation des futures fonctions Drummer et MIDI.

### 11\. Mon avis final

Je ne souhaite pas que nous remplacions tout ce qui existe.

Le serveur Web actuel fait correctement son travail. Les interfaces Python sont globalement pertinentes et les communications avec JACK et SooperLooper sont suffisamment découplées pour constituer une bonne base.

En revanche, je considère trois changements comme particulièrement importants :

1

Protéger le moteur audio

L'interface ne doit jamais interrompre une session musicale simplement parce qu'on l'ouvre.

2

Centraliser la gestion des services

Une seule couche doit décider quand JACK peut être arrêté, redémarré ou reconfiguré.

3

Fiabiliser les retours d'état

Le navigateur doit afficher ce que les moteurs font réellement, pas simplement les commandes qui leur ont été envoyées.

### Ce que je ferais maintenant

Je commencerais par la phase 1, sans toucher au graphisme ni modifier le fonctionnement des boucles.

Je te propose de faire réaliser à GitHub Copilot une première série de modifications très ciblées :

* Corriger le sondage automatique des fréquences.

* Créer `AudioLifecycleManager`.

* Sécuriser les opérations concurrentes.

* Ajouter les tests correspondants.

* Mettre à jour le README et les NOTES.

Nous pourrons ensuite valider chaque modification sur ton Raspberry Pi 4 avec la POD Studio UX1 avant de passer à la refactorisation.

Mon objectif est simple : l'interface doit devenir une véritable console de pilotage de l'instrument, et non un élément susceptible de perturber son fonctionnement.

## Suivi d'avancement (2026-12-21)

Les protections opérationnelles suivantes ont été mises en œuvre dans le dépôt :

* le chargement de la page ne lance plus automatiquement la détection ALSA ;
* la détection est accessible depuis un bouton explicite avec confirmation ;
* les opérations de sondage, redémarrage et application audio passent par un verrou
  commun de cycle de vie ;
* les réglages transport sont sérialisés avec un léger debounce ;
* l'endpoint `GET /system/status` expose les états systèmes disponibles ;
* l'application des réglages utilise une redirection GET afin qu'un
  rafraîchissement ne rejoue pas le POST.

Les refactorisations structurelles de grande ampleur (séparation complète des
routes, templates statiques et gestionnaires de services) restent un chantier
progressif. Les validations matérielles, les confirmations d'exécution OSC
observables et les tests navigateur restent à effectuer sur le Raspberry Pi.

## Validation cible du 21 décembre 2026

Sur le Raspberry Pi accessible à `192.168.8.51` :

* JACK, transport, SooperLooper et le service web sont actifs.
* La POD Studio UX1 est visible dans ALSA sous `PODStudioUX1`.
* Les ports système JACK sont routés vers les quatre ports communs
  SooperLooper.
* `/system/status` répond 200 et rapporte les trois services actifs.
* Le chargement de la page ne fait pas varier le compteur de redémarrages JACK
  et ne déclenche pas la détection `/sample-rates`.
* Les contrôles volume/panoramique SooperLooper ont été réobservés comme
  appliqués sur la cible.
* Hydrogen 1.2.2 est installé et expose hors écran les sorties JACK
  `Hydrogen:out_L`/`Hydrogen:out_R`, ainsi que les ports ALSA MIDI
  `Hydrogen Midi-In`/`Hydrogen Midi-Out`.
* Mido voit ces ports avec les noms vérifiés `Hydrogen:Hydrogen Midi-In 129:0`
  et `Hydrogen:Hydrogen Midi-Out 129:1`.
* Hydrogen expose un socket OSC UDP sur le port 9000 lorsqu'OSC est activé
  dans une configuration temporaire. Les commandes documentées PLAY/STOP/BPM
  sont encodées par le nouveau helper sans prétendre que le démarrage réel
  des services ait été validé.
* SooperLooper 1.7.8 expose `sync_source=-1` pour JACK, les modes quantize
  0/1/2/3 pour off/cycle/8th/loop, et les paramètres par loop `sync`,
  `playback_sync` et `quantize`.
* Le runner SooperLooper sélectionne JACK comme source globale et active
  `sync` sur les quatre loops au démarrage. Il lit la signature active de
  `jack_transport` avant de régler la longueur du cycle.
* L'interface expose un profil SYNC global et des boutons contextuels par loop;
  la source et les réglages techniques individuels ne sont plus affichés.
* La réponse globale `/get sync_source` de SooperLooper 1.7.8 place la valeur
  réelle dans l'argument float (`-1.0` pour JACK); l'identifiant entier associé
  n'est pas la valeur de la source.

Les mappings MIDI Hydrogen vers des actions internes ne sont pas envoyés
automatiquement : aucune table cible n'a été approuvée ou appris sur la session
physique. La validation audio à l'écoute, les actions sur un contrôleur MIDI réel
et une session graphique Hydrogen restent hors portée de cette vérification.

## Preset de démarrage SooperLooper (dépôt, non déployé)

Le runner applique le preset standard uniquement après que JACK Transport et
l'interface OSC SooperLooper répondent et que les quatre loops sont présentes.
Il force Multi, Loop Sync et la source JACK; pour chaque loop, il applique
`sync=true`, `playback_sync=true`, Quantize Cycle (`1`),
`overdub_quantized=true`, Round/Relative Sync/Mute Quantized OFF, volume 100 %
et pan centré. Le nombre de croches par cycle est calculé avec
`beats_per_bar × 8 / beat_type` depuis la signature JACK active. Il relit
l'état OSC avant de persister ces valeurs. Une erreur ou une divergence
empêche le runner d'annoncer le preset comme actif. Le service SooperLooper
est ordonné après le service transport pour lire cette signature.

Le profil SYNC OFF applique explicitement `sync=false`,
`playback_sync=false`, Quantize Off et les trois autres options OFF; il ne
restaure pas d'anciennes préférences de loop. Les changements à chaud restent
en attente tant que l'une des quatre pistes n'est pas Off ou Paused; après
application, les quatre pistes sont relues et une tentative de restauration
est faite en cas d'échec. Cycle suit une mesure de la signature courante, mais
n'est pas équivalent au Loop Quantize du Boss RC-50. Loop Quantize SooperLooper
utilise la longueur d'une loop sans garantir que la première loop devienne la
référence des suivantes. Une demande SYNC pendant la lecture peut rester
en attente, car l'interface à deux boutons ne propose pas Pause en lecture;
aucune piste n'est interrompue de force. La version modifiée du dépôt n'a pas
été déployée sur le Raspberry Pi.

La réconciliation SYNC est confiée à un worker du service web, indépendant du
navigateur. La piste doit avoir `state` Off/Paused, `waiting=false` et
`next_state=-1` pour chacune des quatre loops, lors de la lecture initiale et
juste avant la transaction. Cette sentinelle inactive est confirmée dans le
code SooperLooper 1.7.8. L'intervalle du worker est de 500 ms avec backoff
plafonné à 5 s si le moteur est indisponible; sans demande, il ne contacte pas
OSC. Les lectures qui alimentent le diagnostic de phase et la réconciliation
Cycle sont faites par une maintenance serveur séparée, limitée à une fois par
seconde. Les GET de statut ne lancent ni cette réconciliation ni l'analyse
mutable de phase.

Les mutations du web et du runner de démarrage prennent un verrou fichier
commun au compte opérateur, en complément du verrou de thread; l'attente expire
après 30 secondes. Il ne couvre pas les clients OSC externes au projet. Un
rollback non confirmé conserve
`recovery_required`, la liste des paramètres non restaurés/non vérifiables et
bloque les demandes suivantes jusqu'à une récupération manuelle; le marqueur
`sync_recovery_required` est sauvegardé dans le fichier de configuration et ne
peut être effacé qu'explicitement après la vérification manuelle du moteur.
Si cette persistance elle-même échoue, l'interface le signale mais le marqueur
ne survivra pas à un redémarrage du service.
SIGTERM
arrête l'acceptation des requêtes et les nouveaux cycles worker, mais laisse
finir une transaction engagée. Le service a un délai de 90 secondes et
`SendSIGKILL=no`: si une transaction dépasse ce délai, systemd ne l'interrompt
pas et le service peut rester en cours d'arrêt jusqu'à sa sortie. Aucun test
audio ni déploiement Raspberry Pi n'est associé à ce changement.

## État d'accomplissement des suggestions

Toutes les suggestions opérationnelles ne sont pas encore réalisées :

* les protections P0, la supervision P1, l'historique XRUN et les commandes
  Hydrogen vérifiées ont été avancées dans le dépôt ;
* CSS et scripts principaux sont désormais servis comme ressources statiques ;
* les routes GET de statut/santé sont extraites dans
  `web/routes/status_routes.py` ;
* les routes POST transport et SooperLooper sont dispatchées depuis
  `web/routes/transport_routes.py` et `web/routes/sooperlooper_routes.py` ;
* les routes audio/configuration/JACK/XRUN sont dispatchées depuis
  `web/routes/audio_routes.py` ;
* le backend conserve ses protections des transitions existantes; l'interface
  Looper est simplifiée en quatre pistes avec deux boutons contextuels et un
  unique contrôle SYNC global ;
* le profil SYNC et les actions contextuelles sont lus/confirmés par le moteur ;
* les anciens blocs POST dupliqués ont été retirés de `web/web.py` ;
* `web/web.py` reste principalement monolithique pour la génération HTML et
  l'application des réglages `/apply` ;
* les tests navigateur JavaScript automatisés dédiés ne sont pas disponibles dans
  cet environnement ;
* les mappings MIDI physiques, la validation à l'écoute et les actions sur
  contrôleur réel restent à qualifier sur une session graphique/audio.

Ces points ne doivent pas être présentés comme terminés. Les modifications
logiciels faisables ont été ajoutées, mais une séparation réelle du serveur Web
et une validation musicale matérielle demandent un chantier/refacturation
ultérieure et des sessions physiques explicites.

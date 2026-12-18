# -*- coding: utf-8 -*-
"""
Configuration et (re)création du conteneur IB Gateway — source de vérité UNIQUE.

Le conteneur `ib-gateway` est créé de deux façons :
  - par docker-compose (profil « ibkr ») : `docker compose --profile ibkr up -d ib-gateway`
  - par l'app elle-même via le SDK Docker : sauvegarde des identifiants, bascule
    live/paper (routes/ibkr.py) et auto-restart après coupure (jobs.py).

Les deux chemins DOIVENT produire la même configuration. Historiquement ce n'était
pas le cas : docker-compose.yml avait reçu READ_ONLY_API=no (sept. 2026) mais les
recréations SDK dupliquaient une liste d'environnement figée sans cette variable.
Le conteneur réellement en prod tournait donc avec l'API en lecture seule et IBKR
rejetait TOUT ordre (erreur 321 « The API interface is currently in Read-Only
mode »), ce que le code interprétait comme « aucun statut reçu ».

Garder docker-compose.yml (service ib-gateway) aligné sur `gateway_environment()`.

Variables de l'image ghcr.io/gnzsnz/ib-gateway (substituées par envsubst dans le
config.ini d'IBC ; une variable absente laisse le réglage du gateway inchangé, donc
en lecture seule sur une installation neuve sans volume persistant) :
  READ_ONLY_API        → IBC ReadOnlyApi           (no  = l'API peut passer des ordres)
  BYPASS_WARNING       → IBC BypassOrderPrecautions (yes = case « Bypass Order
                         Precautions for API Orders » cochée ; sinon un ordre qui
                         déclenche une précaution — taille, valeur, % du capital —
                         ouvre un dialogue que personne ne peut valider → rejet)
  ALLOW_BLIND_TRADING  → IBC AllowBlindTrading     (yes = pas de dialogue « blind
                         trading » quand le compte n'a pas d'abonnement temps réel
                         pour le titre ; défaut de l'image : no)
"""
import logging
import os
import threading

logger = logging.getLogger(__name__)

GATEWAY_IMAGE = 'ghcr.io/gnzsnz/ib-gateway:stable'
GATEWAY_CONTAINER = 'momentum-app-ib-gateway-1'
GATEWAY_NETWORK = 'momentum-app_internal'
GATEWAY_ALIAS = 'ib-gateway'   # alias DNS attendu par IBKRService(host='ib-gateway')

# Port SOCAT du gateway (accessible depuis le réseau Docker) selon le mode.
# Live  : API interne 4001 → socat 4003
# Paper : API interne 4002 → socat 4004
SOCAT_PORT = {'live': 4003, 'paper': 4004}


def gateway_environment(username: str, password: str, trading_mode: str) -> dict:
    """Environnement du conteneur — identique à `services.ib-gateway` du compose."""
    return {
        'TWS_USERID': username,
        'TWS_PASSWORD': password,
        'TRADING_MODE': trading_mode,
        'TWS_SETTINGS_PATH': '/home/ibgateway/Jts',
        'VNC_SERVER_PASSWORD': os.environ.get('VNC_PASSWORD') or 'changeme',
        'TWS_ACCEPT_INCOMING': 'accept',
        # IBKR n'autorise qu'UNE session de trading par identifiant : ouvrir IBKR
        # Mobile / Client Portal avec le même identifiant affiche « Existing session
        # detected » sur le gateway. manual (défaut) = le gateway cède et reste bloqué
        # jusqu'au redémarrage ; primary = il reprend la main et éjecte l'appli.
        # Solution propre : un second identifiant IBKR dédié à l'API.
        'EXISTING_SESSION_DETECTED_ACTION': os.environ.get('IB_EXISTING_SESSION_ACTION') or 'manual',
        # --- Ordres via API (voir docstring du module) ---
        'READ_ONLY_API': os.environ.get('IB_READ_ONLY_API') or 'no',
        'BYPASS_WARNING': os.environ.get('IB_BYPASS_WARNING') or 'yes',
        'ALLOW_BLIND_TRADING': os.environ.get('IB_ALLOW_BLIND_TRADING') or 'yes',
        # Restart quotidien programmé (soft restart IBC : garde la session, PAS de 2FA)
        # Doit tourner AVANT la maintenance forcée IBKR (~minuit ET) pour éviter le crash
        'AUTO_RESTART_TIME': '11:30 PM',
        'TIME_ZONE': 'America/New_York',
        # 2FA non validée → IBC s'ARRÊTE (code 87) au lieu de relancer une 2FA toutes
        # les ~3 min indéfiniment. Les relances sont pilotées par l'app avec
        # espacement (`watchdog_decide`) : relancer ici + autoheal avait produit
        # ~100 demandes 2FA/jour en déc. 2026.
        'RELOGIN_AFTER_TWOFA_TIMEOUT': 'no',
        'TWOFA_TIMEOUT_ACTION': 'exit',
    }


def gateway_healthcheck() -> dict:
    """
    Teste le port 4001 (process Java réel). Si le gateway crashe, ce port tombe
    même si socat/4003 répond encore → détection fiable du crash. Durées en ns
    (format attendu par le SDK Docker).
    """
    return {
        'test': ["CMD-SHELL", "bash -c 'echo > /dev/tcp/127.0.0.1/4001' || exit 1"],
        'interval': 60_000_000_000,
        'timeout': 10_000_000_000,
        'retries': 3,
        'start_period': 180_000_000_000,
    }


def recreate_gateway(username: str, password: str, trading_mode: str) -> None:
    """
    Supprime puis recrée le conteneur IB Gateway via le SDK Docker, en répliquant
    les options du docker-compose.yml (env, healthcheck, pas de restart Docker ni
    d'autoheal, VNC local, alias réseau). Bloquant (~2 s) ; le gateway met ensuite
    ~90 s à démarrer et demande une 2FA sur le téléphone IBKR.
    """
    import docker as docker_sdk
    client = docker_sdk.from_env()
    for c in client.containers.list(all=True, filters={'name': GATEWAY_ALIAS}):
        try:
            c.stop(timeout=10)
            c.remove()
        except Exception as e:  # conteneur déjà parti : on continue
            logger.warning('recreate_gateway: arrêt de %s : %s', c.name, e)
    # Créer sans démarrer, puis connecter au réseau avec l'alias DNS 'ib-gateway'
    # (sinon seul le nom du conteneur est résolvable et l'app échoue en
    # "name resolution"). docker-compose crée cet alias automatiquement, le SDK
    # doit le faire explicitement.
    container = client.containers.create(
        GATEWAY_IMAGE,
        name=GATEWAY_CONTAINER,
        detach=True,
        # Ni restart Docker ni autoheal : chaque relance = une demande 2FA. C'est
        # le watchdog de l'app qui relance, avec espacement après 3 échecs.
        restart_policy={'Name': 'no'},
        environment=gateway_environment(username, password, trading_mode),
        ports={'5900/tcp': ('127.0.0.1', 5900)},
        healthcheck=gateway_healthcheck(),
    )
    client.networks.get(GATEWAY_NETWORK).connect(container, aliases=[GATEWAY_ALIAS])
    container.start()
    logger.info('IB Gateway recréé (mode=%s, alias=%s)', trading_mode, GATEWAY_ALIAS)


def recreate_gateway_async(username: str, password: str, trading_mode: str) -> None:
    """Variante non bloquante pour les routes HTTP (le gateway met ~90 s + 2FA)."""
    def _run():
        try:
            recreate_gateway(username, password, trading_mode)
        except Exception as e:
            logger.warning('recreate_gateway_async: %s', e)
    threading.Thread(target=_run, daemon=True).start()


# ---------------------------------------------------------------------------
# Watchdog : relance du gateway avec espacement après échecs 2FA
# ---------------------------------------------------------------------------
# Chaque démarrage du gateway sans session valide envoie une demande 2FA sur
# IBKR Mobile. Les 3 premiers échecs sont relancés au tick suivant ; ensuite
# l'intervalle double (30 min → 1 h → 2 h → 4 h → 8 h max) et UNE notification
# prévient l'utilisateur. Toute connexion API réussie remet le compteur à zéro.

WATCHDOG_KEY = 'ibkr_gateway_watchdog'      # état JSON dans Settings
WATCHDOG_SWITCH_KEY = 'ibkr_gateway_watchdog_enabled'   # 'false' = pas de relance
FREE_RETRIES = 3              # échecs relancés sans délai
BACKOFF_BASE_MIN = 30
BACKOFF_MAX_MIN = 8 * 60
ATTEMPT_WINDOW_S = 8 * 60     # login (~1,5 min) + fenêtre 2FA (~3 min) + marge
CRASH_AFTER_S = 30 * 60       # arrêt après > 30 min de vie = nouvelle coupure, pas un échec 2FA


def backoff_minutes(fails: int) -> int:
    """Délai avant la prochaine relance après `fails` échecs consécutifs."""
    if fails < FREE_RETRIES:
        return 0
    return min(BACKOFF_BASE_MIN * 2 ** (fails - FREE_RETRIES), BACKOFF_MAX_MIN)


def _empty_watchdog_state() -> dict:
    return {'fails': 0, 'next_retry': None, 'counted': None, 'notified': False}


def watchdog_decide(api_up: bool, container: dict, state: dict, now):
    """
    Décision pure (testée) du watchdog.

    container : {'status': running|exited|created|dead|restarting|missing,
                 'health': healthy|unhealthy|starting|None,
                 'started_at': datetime|None, 'finished_at': datetime|None}
    state     : état persistant (voir `_empty_watchdog_state`), next_retry en
                datetime naïf UTC comme `now`.
    Returns (action, state, notify) — action ∈ {'none','wait','start','stop'},
    notify = True quand le palier d'espacement vient d'être atteint.
    """
    from datetime import timedelta
    st = {**_empty_watchdog_state(), **(state or {})}
    notify = False

    if api_up:
        return 'none', _empty_watchdog_state(), False

    status = container.get('status', 'missing')
    started = container.get('started_at')

    def _count_failure(attempt_id):
        nonlocal notify
        st['fails'] += 1
        st['counted'] = attempt_id
        st['next_retry'] = now + timedelta(minutes=backoff_minutes(st['fails']))
        if st['fails'] >= FREE_RETRIES and not st['notified']:
            st['notified'] = notify = True

    if status == 'missing':
        return 'none', st, False

    if status in ('running', 'restarting'):
        if container.get('health') == 'healthy':
            return 'none', st, False      # gateway connecté : souci côté API, pas de 2FA à refaire
        if started is None or (now - started).total_seconds() < ATTEMPT_WINDOW_S:
            return 'wait', st, False      # tentative de login / 2FA en cours
        # Bloqué sans session au-delà de la fenêtre 2FA → tentative échouée
        attempt = started.isoformat()
        if st['counted'] != attempt:
            _count_failure(attempt)
        return 'stop', st, notify

    # Conteneur arrêté (2FA expirée → IBC exit 87, crash, reboot de l'hôte)
    if started is not None:
        attempt = started.isoformat()
        if st['counted'] != attempt:
            finished = container.get('finished_at')
            lived = (finished - started).total_seconds() if finished else 0
            if lived > CRASH_AFTER_S:
                # Il a tourné longtemps (donc était connecté) : nouvelle coupure
                st = {**_empty_watchdog_state(), 'counted': attempt}
            else:
                _count_failure(attempt)
    if st['next_retry'] is None or now >= st['next_retry']:
        return 'start', st, notify
    return 'wait', st, notify


def _parse_docker_ts(value):
    """'2026-12-18T13:38:03.439389559Z' → datetime naïf UTC (None si jamais)."""
    from datetime import datetime
    if not value or value.startswith('0001-'):
        return None
    base = value.rstrip('Z').split('.')[0]
    try:
        return datetime.strptime(base, '%Y-%m-%dT%H:%M:%S')
    except ValueError:
        return None


def _container_state(client) -> tuple:
    """(conteneur SDK | None, dict d'état pour watchdog_decide)."""
    import docker as docker_sdk
    try:
        c = client.containers.get(GATEWAY_CONTAINER)
    except docker_sdk.errors.NotFound:
        return None, {'status': 'missing'}
    s = c.attrs.get('State', {})
    return c, {
        'status': s.get('Status', 'missing'),
        'health': (s.get('Health') or {}).get('Status'),
        'started_at': _parse_docker_ts(s.get('StartedAt')),
        'finished_at': _parse_docker_ts(s.get('FinishedAt')),
        'exit_code': s.get('ExitCode'),
    }


def load_watchdog_state() -> dict:
    import json
    from datetime import datetime
    from models import Settings
    try:
        st = json.loads(Settings.get(WATCHDOG_KEY) or '{}')
    except ValueError:
        st = {}
    if st.get('next_retry'):
        st['next_retry'] = datetime.fromisoformat(st['next_retry'])
    return {**_empty_watchdog_state(), **st}


def save_watchdog_state(state: dict) -> None:
    import json
    from models import Settings
    st = dict(state)
    if st.get('next_retry') is not None:
        st['next_retry'] = st['next_retry'].isoformat()
    Settings.set(WATCHDOG_KEY, json.dumps(st))


def reset_watchdog() -> None:
    """À appeler quand l'utilisateur relance volontairement le gateway."""
    save_watchdog_state(_empty_watchdog_state())


def run_gateway_watchdog(api_up: bool) -> str:
    """
    Exécute le watchdog (contexte Flask requis). Appelé par les crons du
    moniteur de marché. Retourne l'action effectuée (pour les logs).
    """
    from datetime import datetime
    from models import Settings

    if (Settings.get(WATCHDOG_SWITCH_KEY) or 'true').lower() == 'false':
        return 'disabled'
    state = load_watchdog_state()
    if api_up and state == _empty_watchdog_state():
        return 'none'           # cas nominal : pas d'appel Docker

    container, cstate = None, {'status': 'missing'}
    if not api_up:
        try:
            import docker as docker_sdk
            container, cstate = _container_state(docker_sdk.from_env())
        except Exception as e:
            logger.warning('gateway watchdog: Docker indisponible (%s)', e)
            return 'error'

    now = datetime.utcnow()
    action, new_state, notify = watchdog_decide(api_up, cstate, state, now)
    if new_state != state:
        save_watchdog_state(new_state)

    try:
        if action == 'start':
            container.start()
            logger.info('gateway watchdog: relance (échecs=%d) — 2FA demandée', new_state['fails'])
        elif action == 'stop':
            container.stop(timeout=10)
            logger.info('gateway watchdog: tentative bloquée arrêtée (échecs=%d)', new_state['fails'])
    except Exception as e:
        logger.warning('gateway watchdog: %s impossible (%s)', action, e)

    if notify:
        _notify_backoff(new_state)
    return action


def _notify_backoff(state: dict) -> None:
    from zoneinfo import ZoneInfo
    from datetime import timezone
    nxt = state.get('next_retry')
    when = (nxt.replace(tzinfo=timezone.utc).astimezone(ZoneInfo('Europe/Paris'))
            .strftime('%H:%M') if nxt else '?')
    try:
        import push_service
        push_service.send_push_all(
            title='🔐 IBKR : 2FA non validée',
            body=(f"{state['fails']} demandes 2FA sans réponse. Relances espacées : "
                  f"prochaine à {when}, puis de moins en moins souvent."),
            url='/', tag='ibkr-2fa-backoff',
        )
    except Exception as e:
        logger.warning('gateway watchdog: push impossible (%s)', e)

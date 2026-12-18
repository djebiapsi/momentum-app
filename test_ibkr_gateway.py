# -*- coding: utf-8 -*-
"""Tests du watchdog IB Gateway (décision pure, sans Docker)."""
from datetime import datetime, timedelta

from ibkr_gateway import (watchdog_decide, backoff_minutes, _parse_docker_ts,
                          FREE_RETRIES, ATTEMPT_WINDOW_S)

NOW = datetime(2026, 12, 18, 14, 0, 0)


def exited(started_min_ago, lived_min=4):
    started = NOW - timedelta(minutes=started_min_ago)
    return {'status': 'exited', 'health': None, 'started_at': started,
            'finished_at': started + timedelta(minutes=lived_min)}


class TestBackoff:
    def test_free_retries_then_doubling_capped(self):
        assert [backoff_minutes(n) for n in range(1, 9)] == [0, 0, 30, 60, 120, 240, 480, 480]


class TestWatchdogDecide:
    def test_api_up_resets_state(self):
        st = {'fails': 5, 'next_retry': NOW, 'counted': 'x', 'notified': True}
        action, new, notify = watchdog_decide(True, {'status': 'running'}, st, NOW)
        assert action == 'none' and new['fails'] == 0 and not new['notified'] and not notify

    def test_attempt_in_progress_waits(self):
        c = {'status': 'running', 'health': 'starting', 'started_at': NOW - timedelta(minutes=3)}
        assert watchdog_decide(False, c, {}, NOW)[0] == 'wait'

    def test_healthy_gateway_is_left_alone(self):
        c = {'status': 'running', 'health': 'healthy', 'started_at': NOW - timedelta(hours=5)}
        assert watchdog_decide(False, c, {}, NOW)[0] == 'none'

    def test_stuck_attempt_is_stopped_and_counted_once(self):
        c = {'status': 'running', 'health': 'unhealthy',
             'started_at': NOW - timedelta(seconds=ATTEMPT_WINDOW_S + 60)}
        action, st, _ = watchdog_decide(False, c, {}, NOW)
        assert action == 'stop' and st['fails'] == 1
        # le tick suivant voit le conteneur arrêté : même tentative, pas recomptée
        c2 = {**c, 'status': 'exited', 'finished_at': NOW}
        action, st, _ = watchdog_decide(False, c2, st, NOW + timedelta(minutes=1))
        assert action == 'start' and st['fails'] == 1

    def test_three_failures_then_spaced_with_single_notification(self):
        st, notifs, t = {}, 0, NOW
        for i in range(1, FREE_RETRIES + 1):
            c = {**exited(5), 'started_at': t - timedelta(minutes=5),
                 'finished_at': t - timedelta(minutes=1)}
            action, st, notify = watchdog_decide(False, c, st, t)
            notifs += notify
            assert st['fails'] == i
            if i < FREE_RETRIES:
                assert action == 'start'           # relance immédiate
            t += timedelta(minutes=15)
        assert action == 'wait' and notifs == 1    # 3e échec : espacement + 1 push
        assert st['next_retry'] == t - timedelta(minutes=15) + timedelta(minutes=30)
        # pendant l'attente : rien, pas de nouvelle notif
        action, st2, notify = watchdog_decide(False, c, st, t)
        assert action == 'wait' and not notify and st2['fails'] == FREE_RETRIES
        # délai écoulé : relance ; 4e échec → 60 min, toujours sans notif
        t = st['next_retry']
        assert watchdog_decide(False, c, st, t)[0] == 'start'
        c4 = {**c, 'started_at': t + timedelta(minutes=1), 'finished_at': t + timedelta(minutes=5)}
        action, st, notify = watchdog_decide(False, c4, st, t + timedelta(minutes=10))
        assert action == 'wait' and not notify and st['fails'] == 4
        assert st['next_retry'] == t + timedelta(minutes=70)

    def test_long_lived_container_stop_is_new_outage(self):
        st = {'fails': 6, 'next_retry': NOW + timedelta(hours=3), 'counted': 'old', 'notified': True}
        action, st, notify = watchdog_decide(False, exited(60 * 24, lived_min=60 * 20), st, NOW)
        assert action == 'start' and st['fails'] == 0 and not st['notified'] and not notify

    def test_missing_container_does_nothing(self):
        assert watchdog_decide(False, {'status': 'missing'}, {}, NOW)[0] == 'none'


class TestParseDockerTs:
    def test_parse(self):
        assert _parse_docker_ts('2026-12-18T13:38:03.439389559Z') == datetime(2026, 12, 18, 13, 38, 3)
        assert _parse_docker_ts('0001-01-01T00:00:00Z') is None
        assert _parse_docker_ts('') is None

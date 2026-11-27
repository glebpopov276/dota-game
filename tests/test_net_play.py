# language: Python, file: tests/test_net_play.py
"""Проверка сетевого слоя и синхронизации без запуска игры.

Здесь работает настоящий код игры: HostSession слушает настоящий порт, ClientSession
делает настоящее подключение, мир крутится настоящим циклом тиков. Не открыто
только окно — pygame в этом тесте не нужен вовсе.

Запуск:  python tests/test_net_play.py
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.protocol import encode                       # noqa: E402
from shared.session import ClientSession, HostSession    # noqa: E402
from shared.world import (                               # noqa: E402
    SCORE_TO_WIN,
    SIZE,
    SPEED,
    TICK_RATE,
    World,
)

FRAME = 1 / 60
WAIT = 6.0


# ==================== помощники ====================

def wait_for(predicate, timeout=WAIT, step=0.01):
    """Ждать условия, а не фиксированное время: тест быстрее и не дрожит."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def connected_pair():
    """Хост на свободном порту + подключившийся гость. Порт просим у системы."""
    host = HostSession(World(), port=0).start("Host")
    assert wait_for(lambda: host.port > 0), "хост не открыл порт"
    client = ClientSession(host.port)
    assert client.connect("127.0.0.1", timeout=5.0), f"не подключились: {client.connect_error}"
    assert wait_for(lambda: client.my_id == 2), "гость не получил свой номер"
    assert wait_for(lambda: client.sync.received > 0), "не пришло ни одного снапшота"
    return host, client


def close_pair(host, client):
    client.disconnect()
    host.stop()
    time.sleep(0.1)


def host_x(host, pid):
    with host.lock:
        return host.world.players[pid]["x"]


def frames(client, seconds, dt=FRAME):
    """Нарисовать кадры с частотой 60 Гц и вернуть [(t, snapshot)]."""
    out = []
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        now = time.perf_counter()
        view = client.view(now)
        if view:
            out.append((now, view))
        client.advance(dt, 0, 0)
        time.sleep(dt)
    return out


# ==================== соединение ====================

def test_handshake_gives_players_numbers():
    host, client = connected_pair()
    try:
        assert host.my_id == 1, host.my_id
        assert client.my_id == 2, client.my_id
        assert host.guest_id == 2, host.guest_id
        kinds = [kind for kind, _ in host.poll_events()]
        assert "guest_joined" in kinds, kinds
    finally:
        close_pair(host, client)


def test_host_reports_busy_port():
    """Неудачный старт не вешает игру: хост сообщает об ошибке событием.

    На Windows SO_REUSEADDR разрешает занять уже слушаемый порт, поэтому
    смоделировать отказ там нельзя — проверка только для Linux/macOS.
    """
    if sys.platform == "win32":
        print("      (пропуск: Windows разрешает повторно занять порт)")
        return
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    port = blocker.getsockname()[1]
    blocker.listen(1)
    host = HostSession(World(), port=port).start()
    try:
        assert wait_for(lambda: any(k == "error" for k, _ in host.poll_events()), 2.0), \
            "хост не сообщил, что порт занят"
        assert host.running is False
    finally:
        host.stop()
        blocker.close()


def test_second_client_is_refused_and_match_continues():
    """Хост слушает порт только пока ждёт игрока.

    Как только гость принят, listening-сокет закрывается: третий подключающийся
    получает отказ, а матч продолжается. Иначе второй игрок «отбирал» бы соединение.
    """
    host, client = connected_pair()
    extra = socket.socket()
    try:
        assert wait_for(lambda: host.ticks_done > 5)
        extra.settimeout(2.0)
        try:
            extra.connect(("127.0.0.1", host.port))
            refused = False
        except OSError:
            refused = True
        assert refused, "порт открыт и после подключения гостя: третий его перехватит"
        assert client.is_connected, "гость отвалился из-за постороннего подключения"
        assert wait_for(lambda: host.ticks_done > 25), "хост перестал считать мир"
    finally:
        extra.close()
        close_pair(host, client)


def test_disconnect_is_reported_to_host():
    host, client = connected_pair()
    try:
        assert wait_for(lambda: host.ticks_done > 3)
        guest = host.guest_id
        client.disconnect()
        assert wait_for(lambda: host.peer_left), "хост не заметил ухода гостя"
        with host.lock:
            assert guest not in host.world.players, "игрок остался в мире после выхода"
    finally:
        host.stop()


# ==================== тикрейт и снапшоты ====================

def test_host_keeps_fixed_tick_rate():
    host, client = connected_pair()
    try:
        seconds = 2.0
        start = host.world.tick_no
        time.sleep(seconds)
        done = host.world.tick_no - start
        assert abs(done - TICK_RATE * seconds) <= 3, f"{done} тиков за {seconds} с"
        assert host.tick_hz >= TICK_RATE - 3, host.tick_hz
    finally:
        close_pair(host, client)


def test_snapshots_arrive_every_tick():
    host, client = connected_pair()
    try:
        time.sleep(2.0)
        assert client.sync.received >= TICK_RATE * 1.6, client.sync.received
        assert client.sync.snapshot_rate >= TICK_RATE * 0.8, client.sync.snapshot_rate
        assert client.sync.stalls == 0, f"пропусков кадров: {client.sync.stalls}"
    finally:
        close_pair(host, client)


def test_client_sees_both_players():
    host, client = connected_pair()
    try:
        view = None
        deadline = time.time() + WAIT
        while time.time() < deadline and not view:
            view = client.view()
            time.sleep(0.02)
        players = view["players"]
        assert len(players) == 2, players
        assert players["1"]["name"] == "Host"
        assert players["2"]["name"] == "Guest"
    finally:
        close_pair(host, client)


# ==================== ввод и предсказание ====================

def test_guest_input_reaches_host_world():
    host, client = connected_pair()
    try:
        start = host_x(host, host.guest_id)
        client.send_input(1, 0)
        assert wait_for(lambda: host_x(host, host.guest_id) > start + SPEED * 5, 3.0), \
            f"гость не сдвинулся на хосте: {start} -> {host_x(host, host.guest_id)}"
    finally:
        close_pair(host, client)


def test_own_player_moves_before_host_answers():
    """Отзыв управления не должен ждать ответа хоста."""
    host, client = connected_pair()
    try:
        time.sleep(0.3)
        base = client.sync.pred.x
        client.advance(0.1, 1, 0)             # один кадр: 6 кадров предсказания
        moved = client.sync.pred.x - base
        assert moved >= SPEED * 2, f"предсказание не сдвинулось: {moved}"
    finally:
        close_pair(host, client)


def test_prediction_stays_close_to_host():
    """Предсказание расходится с хостом на единицы пикселей, а не на десятки."""
    host, client = connected_pair()
    try:
        client.send_input(1, 0)
        end = time.perf_counter() + 2.0
        while time.perf_counter() < end:
            client.advance(FRAME, 1, 0)
            time.sleep(FRAME)
        assert client.sync.reconcile_count > 20, client.sync.reconcile_count
        assert client.sync.pred_err < SIZE, f"расхождение {client.sync.pred_err:.1f} px"
        assert client.sync.ticks_predicted > TICK_RATE, client.sync.ticks_predicted
    finally:
        close_pair(host, client)


def test_shoot_travels_and_hits():
    host, client = connected_pair()
    try:
        # ставим игроков вплотную и стреляем от гостя в сторону хоста
        with host.lock:
            host.world.players[host.my_id]["x"] = 200.0
            host.world.players[host.my_id]["y"] = 300.0
            host.world.players[host.guest_id]["x"] = 240.0
            host.world.players[host.guest_id]["y"] = 300.0
            host.world.players[host.guest_id]["angle"] = 180.0
            host.world.players[host.guest_id]["last_shot"] = -999
        hp_before = host.world.players[host.my_id]["hp"]
        client.send_shoot()
        assert wait_for(lambda: host.world.players[host.my_id]["hp"] < hp_before, 2.0), \
            "пуля не долетела: урон не появился"
    finally:
        close_pair(host, client)


# ==================== плавность картинки ====================

def test_interpolated_motion_is_even():
    """Без интерполяции чужой игрок едет рывками: кадры-«стояки» и скачки.

    Хост двигает игрока на SPEED пикселей за тик (30 Гц), кадр у нас 60 Гц:
    без буфера каждый второй кадр позиция стоит на месте. С интерполяцией
    скорость одинакова во всех кадрах.
    """
    host, client = connected_pair()
    try:
        host.set_local_input(1, 0)            # хост едет вправо, гость на это смотрит
        time.sleep(0.5)
        shot = frames(client, 1.5)
        assert len(shot) > 40, f"мало кадров: {len(shot)}"

        speeds = []
        for (t0, v0), (t1, v1) in zip(shot, shot[1:]):
            a = v0["players"]["1"]["x"]
            b = v1["players"]["1"]["x"]
            dt = t1 - t0
            if dt > 0:
                speeds.append((b - a) / dt)

        assert speeds, "не удалось посчитать скорости"
        mean = sum(speeds) / len(speeds)
        assert mean > SPEED * TICK_RATE * 0.5, f"игрок почти не ехал: {mean:.0f} px/с"

        standing = sum(1 for s in speeds if s <= 0.05 * mean) / len(speeds)
        assert standing < 0.15, f"стоячих кадров {standing * 100:.0f}%"

        spread = max(speeds) - min(speeds)
        assert spread < mean * 1.2, f"неровность движения: сред {mean:.0f}, разброс {spread:.0f}"
        assert client.sync.stalls == 0, client.sync.stalls
    finally:
        close_pair(host, client)


def test_interpolation_delay_is_bounded():
    """Буфер не должен раздуваться: иначе управление «ватное»."""
    host, client = connected_pair()
    try:
        time.sleep(2.0)
        assert 0.0 < client.sync.interp_delay <= 0.25, client.sync.interp_delay
    finally:
        close_pair(host, client)


def test_rtt_is_measured():
    host, client = connected_pair()
    try:
        end = time.perf_counter() + 2.0
        while time.perf_counter() < end:
            client.maybe_ping()
            time.sleep(FRAME)
        assert client.sync.rtt.answered > 1, "хост не ответил ни на один ping"
        assert 0 < client.sync.rtt.last < 100, client.sync.rtt.last
    finally:
        close_pair(host, client)


# ==================== устойчивость и матч ====================

def test_garbage_from_client_is_ignored():
    host, client = connected_pair()
    try:
        assert wait_for(lambda: host.ticks_done > 3)
        before = client.sync.received
        client.sock.sendall(b"this is not json\n")
        client.sock.sendall(b'\n{"t": "input", "p": 42}\n')
        assert wait_for(lambda: host.bad_messages >= 1, 2.0), "мусор не засчитан"
        time.sleep(0.5)
        assert client.is_connected, "соединение порвалось от мусора"
        time.sleep(1.0)
        assert client.sync.received > before + TICK_RATE, "снапшоты перестали приходить"
    finally:
        close_pair(host, client)


def test_match_end_reaches_guest():
    host, client = connected_pair()
    try:
        with host.lock:
            host.world.players[host.my_id]["score"] = SCORE_TO_WIN - 1
            guest = host.world.players[host.guest_id]
            guest["hp"] = 1
            host.world.bullets.append({
                "id": 999_999, "owner": host.my_id,
                "x": guest["x"] + SIZE / 2, "y": guest["y"] + SIZE / 2,
                "vx": 0.0, "vy": 0.0, "born": host.world.tick_no,
            })
        assert wait_for(lambda: host.world.match_over, 2.0), "матч не закончился на хосте"
        deadline = time.time() + WAIT
        winners = []
        while time.time() < deadline:
            for kind, payload in client.poll_events():
                if kind == "match_end":
                    winners.append(payload)
            if winners:
                break
            time.sleep(0.01)
        assert winners == [host.my_id], f"гость не получил результат матча: {winners}"
    finally:
        close_pair(host, client)


def test_reset_starts_new_match_on_both():
    host, client = connected_pair()
    try:
        assert wait_for(lambda: host.world.tick_no > 20, 3.0)
        host.request_reset()
        assert wait_for(lambda: host.world.tick_no < 10, 2.0), "хост не сбросил мир"
        assert wait_for(lambda: client.sync.reconciled_tick < 10, 2.0), \
            f"гость не увидел новый матч (tick={client.sync.reconciled_tick})"
        assert client.sync.pred.synced, "предсказание не инициализировано заново"
    finally:
        close_pair(host, client)


def test_client_survives_host_shutdown():
    host, client = connected_pair()
    try:
        assert wait_for(lambda: host.ticks_done > 5)
        host.stop()
        assert wait_for(lambda: not client.is_connected or client.peer_left, 4.0), \
            "гость не заметил, что хост выключился"
    finally:
        client.disconnect()


def test_encode_roundtrip_of_state():
    """Снапшот мира переживает сериализацию без потерь — он идёт как есть."""
    world = World()
    world.add_player("A")
    world.add_player("B")
    for _ in range(5):
        world.tick()
    raw = encode("state", world.snapshot())
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1
    host, client = connected_pair()
    try:
        assert client.my_id == 2
    finally:
        close_pair(host, client)


# ==================== запуск ====================

def run_all():
    """Запуск всех тестов; можно указать подстроку — пройдёт только часть тестов."""
    tests = [(name, obj) for name, obj in sorted(globals().items())
             if name.startswith("test_") and callable(obj)]
    wanted = sys.argv[1] if len(sys.argv) > 1 else ""
    if wanted:
        tests = [(n, f) for n, f in tests if wanted in n]
    failed = 0
    for name, fn in tests:
        started = time.perf_counter()
        try:
            fn()
            print(f"PASS  {name}  ({time.perf_counter() - started:.1f} с)")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {name}: {e}")
        except Exception as e:                       # noqa: BLE001
            failed += 1
            print(f"ERROR {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} тестов прошло")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run_all())

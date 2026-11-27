# language: Python, file: tests/test_sync.py
"""Юнит-тесты симуляции и клиентской синхронизации. Без графики и без сети.

Запуск:  python tests/test_sync.py
"""
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.protocol import decode_safe, encode           # noqa: E402
from shared.sync import (                                 # noqa: E402
    PredictedPlayer,
    SnapshotBuffer,
    interpolate,
    lerp_angle,
    ticks_between,
)
from shared.world import (                                # noqa: E402
    BULLET_LIFE_T,
    H,
    SCORE_TO_WIN,
    SHOOT_COOLDOWN_T,
    SIZE,
    SPEED,
    TICK_RATE,
    W,
    World,
    step_position,
)

EPS = 1e-9


# ---------- правила движения ----------

def test_step_position_stays_in_arena():
    x, y = 0.0, 0.0
    for _ in range(200):
        x, y = step_position(x, y, -1, -1)
    assert (x, y) == (0.0, 0.0), (x, y)

    x, y = float(W), float(H)
    for _ in range(200):
        x, y = step_position(x, y, 1, 1)
    assert x == W - SIZE and y == H - SIZE, (x, y)


def test_diagonal_is_not_faster_than_straight():
    """Диагональ даёт тот же путь за тик, что и движение по оси."""
    straight_x, straight_y = step_position(100.0, 100.0, 1, 0)
    diag_x, diag_y = step_position(100.0, 100.0, 1, 1)
    straight_len = math.hypot(straight_x - 100.0, straight_y - 100.0)
    diag_len = math.hypot(diag_x - 100.0, diag_y - 100.0)
    assert abs(straight_len - SPEED) < EPS
    assert abs(diag_len - SPEED) < EPS, diag_len


def test_lerp_angle_goes_the_short_way():
    # 350 -> 10 градусов: надо +20, а не -340
    got = lerp_angle(350.0, 10.0, 1.0)
    assert abs(got - 370.0) < EPS, got


# ---------- симуляция мира ----------

def test_simulation_does_not_depend_on_wall_clock():
    """Смысл фиксированного тикрейта: одинаковый ввод даёт одинаковый мир,
    даже если между тиками прошло разное реальное время."""

    def run(pausing):
        world = World()
        pid = world.add_player("P")
        world.set_input(pid, 1, 1)
        for i in range(40):
            if pausing:
                time.sleep(0.02)          # 40 * 20 мс = 0.8 с реального времени
            world.tick()
            if i == 20:
                world.set_input(pid, -1, 0)
        return world.snapshot()

    fast, slow = run(pausing=False), run(pausing=True)
    a = fast["players"]["1"]
    b = slow["players"]["1"]
    assert abs(a["x"] - b["x"]) < EPS, (a["x"], b["x"])
    assert abs(a["y"] - b["y"]) < EPS, (a["y"], b["y"])
    assert abs(a["angle"] - b["angle"]) < EPS


def test_shoot_cooldown_is_counted_in_ticks():
    world = World()
    pid = world.add_player("P")
    assert world.shoot(pid) is True
    for _ in range(SHOOT_COOLDOWN_T - 1):
        world.tick()
        assert world.shoot(pid) is False, "кулдаун закончился раньше времени"
    world.tick()
    assert world.shoot(pid) is True


def test_bullet_expires_after_its_lifetime_in_ticks():
    world = World()
    pid = world.add_player("P")
    world.shoot(pid)
    world.bullets[0]["vx"] = 0.0          # выключим полёт: проверяем именно время жизни
    world.bullets[0]["vy"] = 0.0
    for _ in range(BULLET_LIFE_T):
        world.tick()
        assert world.bullets, "пуля исчезла раньше времени"
    world.tick()
    assert world.bullets == [], "пуля должна сгореть по истечении BULLET_LIFE_T тиков"


def test_match_ends_after_score_to_win_kills():
    world = World()
    shooter = world.add_player("Host")
    victim = world.add_player("Guest")
    world.set_input(shooter, 0, 0)        # стоим, целимся вправо (угол 0)

    guard = 0
    while not world.match_over and guard < 5000:
        guard += 1
        if not world.players[victim]["alive"]:        # «ручной» респаун убитого
            world.players[victim]["alive"] = True
            world.players[victim]["hp"] = 100
        world.players[victim]["x"] = world.players[shooter]["x"] + 40
        world.players[victim]["y"] = world.players[shooter]["y"]
        world.players[shooter]["last_shot"] = -999        # не ждём кулдаун
        world.shoot(shooter)
        world.tick()

    assert world.match_over, "матч не закончился"
    assert world.winner_id == shooter
    assert world.players[shooter]["score"] == SCORE_TO_WIN
    assert guard < 5000


def test_snapshot_exposes_tick_and_bullet_ids():
    world = World()
    pid = world.add_player("P")
    world.tick()
    world.shoot(pid)
    snap = world.snapshot()
    assert snap["tick"] == 1
    assert snap["bullets"] and "i" in snap["bullets"][0]


def test_reset_restarts_the_match():
    world = World()
    a = world.add_player("A")
    world.tick()
    world.tick()
    world.players[a]["hp"] = 20
    world.players[a]["score"] = 3
    world.reset()
    snap = world.snapshot()
    assert snap["tick"] == 0, "тики должны обнулиться — клиент по этому сбрасывает предсказание"
    assert snap["players"]["1"]["hp"] == 100
    assert snap["players"]["1"]["score"] == 0
    assert snap["match_over"] is False


def test_dead_player_respawns_at_center():
    world = World()
    pid = world.add_player("P")
    world.players[pid]["x"] = 5.0
    world.players[pid]["y"] = 5.0
    world.players[pid]["alive"] = False
    world.players[pid]["respawn_at"] = world.tick_no + 1
    world.tick()
    assert world.players[pid]["alive"], "игрок не воскрес"
    assert world.players[pid]["x"] == W // 2


# ---------- интерполяция ----------

def _snap(tick, x, y, bullets=None):
    return {
        "tick": tick,
        "players": {"1": {"x": x, "y": y, "hp": 100, "alive": True,
                          "angle": 0.0, "name": "P", "score": 0}},
        "bullets": bullets or [],
    }


def test_interpolate_middle_of_two_snapshots():
    got = interpolate(_snap(1, 10.0, 20.0), _snap(2, 30.0, 40.0), 0.5)
    p = got["players"]["1"]
    assert p["x"] == 20.0 and p["y"] == 30.0, p


def test_interpolate_matches_bullets_by_id():
    s0 = _snap(1, 0.0, 0.0, bullets=[{"i": 1, "x": 0.0, "y": 0.0},
                                     {"i": 2, "x": 10.0, "y": 0.0}])
    s1 = _snap(2, 0.0, 0.0, bullets=[{"i": 2, "x": 20.0, "y": 0.0},
                                     {"i": 3, "x": 50.0, "y": 50.0}])
    got = interpolate(s0, s1, 0.5)
    by_id = {b["i"]: b for b in got["bullets"]}
    assert 1 not in by_id, "исчезнувшую пулю надо убрать"
    assert by_id[2]["x"] == 15.0, by_id
    assert by_id[3]["x"] == 50.0, "новую пулю берём из нового снапшота"


def test_buffer_interpolates_between_arrivals():
    buf = SnapshotBuffer()
    buf.delay = 0.06
    t0, t1 = 1.000, 1.033
    buf.push(_snap(1, 0.0, 0.0), now=t0)
    buf.push(_snap(2, 100.0, 0.0), now=t1)

    now = t0 + (t1 - t0) * 0.5 + buf.delay      # середина между снапшотами с учётом буфера
    got = buf.sample(now=now)
    assert 40 < got["players"]["1"]["x"] < 60, got["players"]["1"]["x"]
    assert 0.3 < got["alpha"] < 0.7, got["alpha"]


def test_buffer_waits_for_second_snapshot_instead_of_guessing():
    buf = SnapshotBuffer()
    buf.delay = 0.06
    buf.push(_snap(1, 42.0, 0.0), now=1.0)
    got = buf.sample(now=1.5)
    assert got["players"]["1"]["x"] == 42.0


def test_buffer_counts_stall_when_network_silent():
    buf = SnapshotBuffer()
    buf.delay = 0.06
    buf.push(_snap(1, 1.0, 0.0), now=1.0)
    buf.push(_snap(2, 2.0, 0.0), now=1.033)
    before = buf.stalls
    buf.sample(now=5.0)                               # сеть молчала 4 с
    assert buf.stalls > before, "провал сети должен попадать в метрику"


def test_buffer_delay_tracks_jitter_not_only_speed():
    """Ровные интервалы — короткий буфер; рваные — длинный."""
    steady = SnapshotBuffer()
    t = 1.0
    for i in range(30):
        steady.push(_snap(i, float(i), 0.0), now=t)
        t += 1 / 30                                # ровно 30 Гц, без джиттера
    assert abs(steady.delay - 1 / 30) < 0.01, steady.delay

    jittery = SnapshotBuffer()
    t = 1.0
    for i in range(30):
        jittery.push(_snap(i, float(i), 0.0), now=t)
        t += 1 / 30 + (0.03 if i % 2 else 0.0)      # то опоздание, то нет
        if t > 5.0:
            break
    avg = sum(jittery._gaps) / len(jittery._gaps)
    assert jittery.delay > avg + 0.01, f"буфер должен расти вслед за джиттером: {jittery.delay:.4f} vs {avg:.4f}"
    assert jittery.delay <= 0.20


def test_ticks_between():
    assert ticks_between(1.0, 1.0) == 0
    assert ticks_between(1.0, 1.1) == 3               # 3 тика по 1/30 с
    assert ticks_between(1.5, 1.0) == 0


# ---------- предсказание ввода ----------

def test_prediction_moves_immediately():
    pred = PredictedPlayer()
    pred.snap_to(100.0, 100.0, 0.0)
    pred.tick(1, 0)
    assert pred.x == 100.0 + SPEED, pred.x


def test_prediction_uses_the_same_rule_as_the_host():
    """Главная проверка предсказания: тот же ввод и то же число тиков дают
    позицию, идентичную позиции на хосте."""
    world = World()
    pid = world.add_player("P")
    start = (world.players[pid]["x"], world.players[pid]["y"])

    pred = PredictedPlayer()
    pred.snap_to(*start, 0.0)

    inputs = [(1, 0)] * 7 + [(1, 1)] * 5 + [(0, -1)] * 9
    for dx, dy in inputs:
        world.set_input(pid, dx, dy)
        world.tick()
        pred.tick(dx, dy)

    me = world.snapshot()["players"]["1"]
    assert abs(me["x"] - pred.x) < EPS, (me["x"], pred.x)
    assert abs(me["y"] - pred.y) < EPS, (me["y"], pred.y)
    assert abs(me["angle"] - pred.angle) < 1e-6, (me["angle"], pred.angle)


def test_reconcile_smooths_small_error():
    pred = PredictedPlayer()
    pred.snap_to(100.0, 100.0, 0.0)
    pred.tick(1, 0)                                   # предсказали 105
    err = pred.reconcile(103.0, 100.0, 0.0, ticks_ahead=0)
    assert err == 2.0
    assert 103.0 < pred.x < 105.0, "мелкую ошибку надо сгладить, а не телепортировать"
    assert pred.x < 105.0


def test_reconcile_snaps_on_big_error():
    pred = PredictedPlayer()
    pred.snap_to(100.0, 100.0, 0.0)
    pred.tick(1, 0)
    pred.reconcile(500.0, 400.0, 0.0, ticks_ahead=0)  # смерть и респаун
    assert abs(pred.x - 500.0) < EPS, "крупное расхождение устраняется телепортом"
    assert abs(pred.y - 400.0) < EPS


def test_reconcile_catches_up_missing_ticks():
    pred = PredictedPlayer()
    pred.snap_to(100.0, 100.0, 0.0)
    pred.tick(1, 0)                                   # предсказали 105
    pred.reconcile(100.0, 100.0, 0.0, ticks_ahead=3)  # хост прислал позицию 3 тика назад
    assert pred.x > 105.0, "подтверждение не должно отбрасывать корабль назад"
    assert pred.x <= 100.0 + SPEED * 3 + EPS, pred.x


# ---------- протокол ----------

def test_protocol_roundtrip():
    raw = encode("input", {"dx": 1, "dy": -1})
    assert raw.endswith(b"\n")
    msg = decode_safe(raw)
    assert msg["t"] == "input" and msg["p"]["dx"] == 1


def test_protocol_survives_garbage():
    for bad in [b"", b"not json", b'{"t": "input", "p": ', b"[1,2,3]",
                b'{"p": {}}', b'{"t": "input", "p": 5}', b"\xff\xfe\x00"]:
        assert decode_safe(bad) is None, bad


def run_all():
    tests = [(name, obj) for name, obj in sorted(globals().items())
             if name.startswith("test_") and callable(obj)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS  {name}")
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

# language: Python, file: tests/test_game_headless.py
"""Проверка игры целиком, но без окна.

SDL_VIDEODRIVER=dummy означает, что окно не создаётся: кадры считаются в памяти.
Так проверяется код самого файла main_pygame - ввод, отрисовка, HUD, - а не только
сетевой слой.

Запуск:  python tests/test_game_headless.py
"""
import os
import sys
import time

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from main_pygame import Game, selfcheck                  # noqa: E402
from shared.world import SIZE, SPEED, TICK_RATE          # noqa: E402
import pygame                                            # noqa: E402

FRAME = 1 / 60


def wait_for(predicate, timeout=8.0, step=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def play(game, frames, dt=FRAME):
    """Прокрутить кадры так же, как это делает Game.run, но без цикла forever."""
    for _ in range(frames):
        game.update(dt)
        game.draw()


class _FakeKeys:
    def __init__(self, held):
        self._held = frozenset(held)

    def __getitem__(self, key):
        return key in self._held


_real_get_pressed = None


def hold(*keys):
    """Подменить клавиатуру: так тест проверяет и маппинг клавиш, а не только мир."""
    global _real_get_pressed
    if _real_get_pressed is None:
        _real_get_pressed = pygame.key.get_pressed
    pygame.key.get_pressed = lambda: _FakeKeys(keys)


def release_keys():
    if _real_get_pressed is not None:
        pygame.key.get_pressed = _real_get_pressed


def make(mode, **kwargs):
    kwargs.setdefault("metrics", False)
    kwargs.setdefault("name", "Tester")
    return Game(mode, **kwargs)


# ==================== тесты ====================

def test_selfcheck_passes():
    assert selfcheck(verbose=False), "встроенная самопроверка провалилась"


def test_local_match_runs_and_moves():
    game = make("local")
    try:
        hold(pygame.K_d, pygame.K_DOWN)     # игрок 1 - WASD, игрок 2 - стрелки
        start1 = game.sess.world.players[game.sess.p1]["x"]
        start2 = game.sess.world.players[game.sess.p2]["y"]
        play(game, int(TICK_RATE * 1.5))
        p1 = game.sess.world.players[game.sess.p1]
        p2 = game.sess.world.players[game.sess.p2]
        assert p1["x"] - start1 >= SPEED * 20, f"игрок 1 не едет: {p1['x'] - start1}"
        assert p2["y"] - start2 >= SPEED * 20, f"игрок 2 не едет: {p2['y'] - start2}"
        seconds = int(TICK_RATE * 1.5) * FRAME
        expected = seconds * TICK_RATE
        assert abs(game.sess.world.tick_no - expected) <= 2, \
            f"{game.sess.world.tick_no} тиков за {seconds:.2f} с (ожидалось {expected:.0f})"
    finally:
        release_keys()
        game.sess.stop()


def test_local_match_shoots_and_scores():
    game = make("local")
    try:
        world = game.sess.world
        world.players[game.sess.p2]["x"] = world.players[game.sess.p1]["x"] + SIZE * 2
        world.players[game.sess.p2]["y"] = world.players[game.sess.p1]["y"]
        world.players[game.sess.p1]["angle"] = 0.0
        hp_before = world.players[game.sess.p2]["hp"]
        play(game, 60, dt=1 / TICK_RATE)
        game.sess.local_shoot()
        play(game, 40, dt=1 / TICK_RATE)
        assert world.players[game.sess.p2]["hp"] < hp_before, "выстрел не долетел"
    finally:
        game.sess.stop()


def test_host_and_client_play_inside_the_game():
    """Хост и гость - два настоящих Game, обмен идёт через настоящий сокет."""
    host = make("host", port=0, name="Hosty")
    guest = None
    try:
        assert wait_for(lambda: host.sess.port > 0), "хост не открыл порт"
        guest = make("client", ip="127.0.0.1", port=host.sess.port, name="Gostyok")
        guest._start_connect()
        assert wait_for(lambda: guest.sess.is_connected), "гость не подключился"
        assert wait_for(lambda: guest.sess.my_id == 2), "гость без номера"

        play(host, 5)
        play(guest, 5)
        view = guest.sess.view()
        assert view and len(view["players"]) == 2, view and view["players"]

        with host.sess.lock:
            names = {p["name"] for p in host.sess.world.players.values()}
        assert "Gostyok" in names, f"имя гостя не дошло: {names}"

        host.sess.set_local_input(1, 0)
        play(host, 30)
        play(guest, 30)
        drawn = guest.sess.view()["players"]["1"]["x"]
        real = host.sess.world.players[host.sess.my_id]["x"]
        # гость рисует прошлое (буфер интерполяции), но не дальше пары тиков
        assert abs(drawn - real) < SPEED * 4, f"картинка отстаёт на {abs(drawn - real):.0f} px"
    finally:
        if guest is not None:
            guest.sess.stop()
        host.sess.stop()


def test_client_draws_own_player_from_prediction():
    host = make("host", port=0)
    guest = None
    try:
        assert wait_for(lambda: host.sess.port > 0)
        guest = make("client", ip="127.0.0.1", port=host.sess.port)
        guest._start_connect()
        assert wait_for(lambda: guest.sess.is_connected and guest.sess.sync.pred.synced)

        guest.sess.send_input(1, 0)
        play(guest, 10)
        view = guest.sess.view()
        mine = view["players"][str(guest.sess.my_id)]
        assert abs(mine["x"] - guest.sess.sync.pred.x) < 1e-6, "свой игрок не из предсказания"
        assert guest.sess.sync.pred.x > 0.0
    finally:
        if guest is not None:
            guest.sess.stop()
        host.sess.stop()


def test_hud_text_and_metrics_survive():
    host = make("host", port=0)
    try:
        play(host, 20)
        host.show_hud = True
        game_view = host.sess.view()
        host.draw_hud(game_view)      # отдельно зовём HUD: он падает чаще всего
        assert host.sess.snapshots_sent == 0  # гостей нет - снапшотов нет
    finally:
        host.sess.stop()


# ==================== запуск ====================

def run_all():
    import pygame
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    wanted = sys.argv[1] if len(sys.argv) > 1 else ""
    if wanted:
        tests = [(n, f) for n, f in tests if wanted in n]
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
    pygame.quit()
    print(f"\n{len(tests) - failed}/{len(tests)} тестов прошло")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run_all())

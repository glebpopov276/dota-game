# language: Python, file: main_pygame.py
"""DOTA Mini Arena — версия для Windows (главный продукт проекта).

Что здесь происходит
--------------------
Игра работает в трёх режимах:

    python main_pygame.py                 одна машина, два игрока (клавиатуры пополам)
    python main_pygame.py --host          хост: сам считает мир и ждёт гостя на порту 5555
    python main_pygame.py --connect IP    гость: шлёт ввод и рисует то, что прислал хост

Симуляция живёт только у хоста и считается фиксированными тиками (TICK_RATE Гц).
Гость рисует мир с буфером интерполяции, а своего игрока двигает предсказанием,
поэтому управление отзывается сразу, даже пока хост не ответил.

Сеть (shared/session.py) и синхронизация (shared/sync.py) вынесены из этого файла:
здесь только окно, ввод и отрисовка. Благодаря этому сетевую часть и плавность
проверяют тесты без запуска игры.

Проверка без окна и без сети:

    python main_pygame.py --selfcheck

"""
import argparse
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from shared.protocol import decode_safe, encode
from shared.session import DEFAULT_PORT, ClientSession, HostSession, clamp_axis
from shared.sync import ClientSync
from shared.world import H, MAX_HP, SIZE, SPEED, TICK_RATE, W, World

TICK = 1.0 / TICK_RATE          # шаг симуляции хоста, сек
FRAME_RATE = 60                 # частота отрисовки, Гц
SCALE = 1.25                    # мир 800x600 -> окно 1000x750
VIEW_W, VIEW_H = int(W * SCALE), int(H * SCALE)

COLOR_BG = (16, 20, 26)
COLOR_ARENA = (26, 32, 40)
COLOR_GRID = (34, 42, 52)
COLOR_TEXT = (226, 232, 238)
COLOR_DIM = (150, 162, 174)
COLOR_OK = (86, 200, 130)
COLOR_WARN = (232, 198, 88)
COLOR_BAD = (228, 92, 92)
COLOR_INFO = (96, 198, 224)
COLOR_BULLET = (240, 214, 120)
PLAYER_COLORS = {1: (208, 74, 74), 2: (74, 138, 208)}


def player_color(pid: int):
    return PLAYER_COLORS.get(int(pid) if str(pid).isdigit() else 0, (170, 150, 210))


# ==================== РЕЖИМ ОДНОЙ МАШИНЫ ====================

class LocalSession:
    """Два игрока на одной клавиатуре без сети.

    Нужен не «для галочки»: на защите проекта обычно один ноутбук, а показать
    игру надо на двоих. Плюс это самый быстрый способ проверить, что правка
    правил движения вообще что-то меняет.
    """

    def __init__(self):
        self.world = World()
        self.p1 = self.world.add_player("Player 1")
        self.p2 = self.world.add_player("Player 2")
        self.my_id = self.p1
        self.peer_left = False
        self.reset_requested = False
        self.match_end_sent = False
        self.ticks_done = 0
        self.tick_hz = 0.0
        self._accum = 0.0
        self._window_start = time.perf_counter()
        self._window_ticks = 0

    @property
    def is_connected(self):
        return True

    def set_local_input(self, dx, dy):
        self.world.set_input(self.p1, clamp_axis(dx), clamp_axis(dy))

    def set_second_input(self, dx, dy):
        self.world.set_input(self.p2, clamp_axis(dx), clamp_axis(dy))

    def local_shoot(self):
        return self.world.shoot(self.p1)

    def second_shoot(self):
        return self.world.shoot(self.p2)

    def request_reset(self):
        self.world.reset()
        self.match_end_sent = False

    def advance(self, dt, *_args):
        """Тикаем фиксированным шагом, как хост: правила не должны отличаться."""
        self._accum += dt
        steps = 0
        while self._accum >= TICK and steps < 5:
            self.world.tick()
            self.ticks_done += 1
            self._window_ticks += 1
            self._accum -= TICK
            steps += 1
        if steps >= 5:
            self._accum = 0.0
        now = time.perf_counter()
        if now - self._window_start >= 1.0:
            self.tick_hz = self._window_ticks / (now - self._window_start)
            self._window_start = now
            self._window_ticks = 0

    def view(self):
        return self.world.snapshot()

    def poll_events(self):
        return ()

    def stop(self):
        pass


# ==================== ЗАПИСЬ ЗАМЕРОВ ====================

class MetricsLog:
    """CSV с метриками по секундам — из него делаются графики для отчёта."""

    FIELDS = ("t", "fps", "tick_hz", "snap_hz", "rtt_ms", "interp_ms",
              "jitter_ms", "stalls", "err_px")

    def __init__(self, path, enabled=True):
        self.path = path
        self.enabled = enabled
        self._fh = None
        if not enabled:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self._fh = open(path, "w", encoding="utf-8")
            self._fh.write(",".join(self.FIELDS) + "\n")
        except OSError:
            self._fh = None

    def write(self, row: dict):
        if self._fh is None:
            return
        self._fh.write(",".join(f"{row.get(k, 0):.3f}" if isinstance(row.get(k), float)
                                else str(row.get(k, 0)) for k in self.FIELDS) + "\n")

    def close(self):
        if self._fh is not None:
            self._fh.close()
            self._fh = None


# ==================== ИГРА ====================

class Game:
    def __init__(self, mode, ip=None, port=DEFAULT_PORT, name="Player",
                 metrics=True, frame_rate=FRAME_RATE):
        import pygame                      # тянем только когда реально нужен экран
        self.pg = pygame
        pygame.init()

        self.mode = mode
        self.port = port
        self.ip = ip
        self.screen = pygame.display.set_mode((VIEW_W, VIEW_H))
        pygame.display.set_caption("DOTA Mini Arena")
        self.clock = pygame.time.Clock()
        self.frame_interval = 1.0 / frame_rate

        self.font = pygame.font.SysFont("arial", 20)
        self.small = pygame.font.SysFont("arial", 15)
        self.big = pygame.font.SysFont("arial", 44, bold=True)

        self.sess = self._make_session(name)

        # гость подключается в фоне: connect() блокирует окно на несколько секунд
        self._connect_thread = None
        self._connect_state = "ready" if mode != "client" else "connecting"
        self._connect_error = ""

        self.status = self._initial_status()
        self.winner_id = None
        self.match_over = False

        self.show_hud = True
        self.running = True
        self._prev_input = None
        self._prev_second = None
        self._prev_mouse = False
        self._prev_key_shoot = False
        self._fps = 0.0
        self._frames = 0
        self._fps_window = 0.0

        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.metrics = MetricsLog(os.path.join(logs_dir(), f"metrics_{mode}_{stamp}.csv"), metrics)
        self._metrics_timer = 0.0
        self._start = time.perf_counter()

    # ---------- подготовка сессии ----------

    def _make_session(self, name):
        if self.mode == "host":
            return HostSession(World(), self.port).start(name)
        if self.mode == "client":
            return ClientSession(self.port, name=name)
        return LocalSession()

    def _initial_status(self):
        if self.mode == "host":
            return f"Ждём второго игрока на порту {self.port}"
        if self.mode == "client":
            return f"Подключение к {self.ip}:{self.port}..."
        return "Игрок 1: WASD + ЛКМ. Игрок 2: стрелки + правая Ctrl"

    def _start_connect(self):
        """Подключаемся фоном и повторяем, пока хост не примется.

        Повтор нужен: если запустить гость раньше хоста, первое подключение
        отобьётся за миллисекунды, и окно висело бы мёртвым.
        """
        import threading

        def worker():
            for attempt in range(40):
                if not self.running:
                    return
                if self.sess.connect(self.ip, timeout=3.0):
                    self._connect_state = "connected"
                    return
                self._connect_error = self.sess.connect_error
                self._connect_state = "retry"
                time.sleep(1.0)
            self._connect_state = "failed"

        self._connect_thread = threading.Thread(target=worker, daemon=True, name="connect")
        self._connect_thread.start()

    # ---------- кадры ----------

    def update(self, dt):
        for kind, payload in self.sess.poll_events():
            self.on_event(kind, payload)

        pg = self.pg
        keys = pg.key.get_pressed()
        wasd = ((1 if keys[pg.K_d] else 0) - (1 if keys[pg.K_a] else 0),
                (1 if keys[pg.K_s] else 0) - (1 if keys[pg.K_w] else 0))
        arrows = ((1 if keys[pg.K_RIGHT] else 0) - (1 if keys[pg.K_LEFT] else 0),
                  (1 if keys[pg.K_DOWN] else 0) - (1 if keys[pg.K_UP] else 0))
        # WASD — игрок 1; стрелки добавляются к нему только в сетевых режимах,
        # в локальном матче стрелки отданы второму игроку.
        dx, dy = wasd if self.mode == "local" else (wasd[0] or arrows[0], wasd[1] or arrows[1])
        mouse_down = bool(pg.mouse.get_pressed()[0])

        if self.mode == "local":
            self.sess.set_local_input(dx, dy)
            self.sess.set_second_input(arrows[0], arrows[1])
            if mouse_down:
                self.sess.local_shoot()
            if keys[pg.K_RCTRL]:
                self.sess.second_shoot()
            self.sess.advance(dt)
            return

        if self.mode == "host":
            self.sess.set_local_input(dx, dy)
            if mouse_down:
                self.sess.local_shoot()
            return

        # гость: ввод уходит на хост, локальное предсказание крутится здесь
        if self.sess.is_connected:
            if (dx, dy) != self._prev_input:
                self._prev_input = (dx, dy)
                self.sess.send_input(dx, dy)
            if mouse_down and not self._prev_mouse:
                self.sess.send_shoot()
            self._prev_mouse = mouse_down
            self.sess.maybe_ping()
        self.sess.advance(dt, dx, dy)

    def on_event(self, kind, payload):
        if kind == "guest_joined":
            self.status = f"Игрок 2 подключился: {payload.get('addr')}"
        elif kind == "welcome":
            self.status = f"Подключено. Ваш номер игрока: {payload}"
        elif kind == "match_end":
            self.winner_id = payload
            self.match_over = True
            self.status = "Матч окончен"
        elif kind == "disconnected":
            self.status = "Соединение потеряно"
            if self.mode == "client":
                self._connect_state = "retry"
        elif kind == "error":
            self.status = str(payload)

    def handle_key(self, event):
        pg = self.pg
        if event.type != pg.KEYDOWN:
            return
        if event.key == pg.K_ESCAPE:
            self.running = False
        elif event.key == pg.K_h:
            self.show_hud = not self.show_hud
        elif event.key == pg.K_r:
            if self.mode == "client":
                self.sess.send_reset()
            else:
                self.sess.request_reset()
                self.match_over = False
        elif event.key == pg.K_SPACE and self.mode == "client" and self._connect_state == "failed":
            self._connect_state = "connecting"
            self._start_connect()

    # ---------- отрисовка ----------

    def draw(self):
        pg, s = self.pg, self.screen
        s.fill(COLOR_BG)
        view = self.sess.view()

        pg.draw.rect(s, COLOR_ARENA, (0, 0, VIEW_W, VIEW_H))
        for gx in range(0, VIEW_W, int(50 * SCALE)):
            pg.draw.line(s, COLOR_GRID, (gx, 0), (gx, VIEW_H))
        for gy in range(0, VIEW_H, int(50 * SCALE)):
            pg.draw.line(s, COLOR_GRID, (0, gy), (VIEW_W, gy))

        if view:
            self.draw_bullets(view.get("bullets") or [])
            self.draw_players(view)
            self.match_over = bool(view.get("match_over"))
            if view.get("winner_id") is not None:
                self.winner_id = view.get("winner_id")
        else:
            self.draw_center("Ожидание мира...", self.status)

        self.draw_hud(view)
        pg.display.flip()

    def draw_players(self, view):
        pg, s = self.pg, self.screen
        players = view.get("players") or {}
        for pid, p in sorted(players.items(), key=lambda kv: str(kv[0])):
            if not p.get("alive", True):
                continue
            color = player_color(pid)
            x = p["x"] * SCALE
            y = p["y"] * SCALE
            cx, cy = x + SIZE * SCALE / 2, y + SIZE * SCALE / 2
            pg.draw.rect(s, color, (x, y, SIZE * SCALE, SIZE * SCALE), border_radius=6)
            pg.draw.rect(s, COLOR_TEXT if str(pid) == str(self.my_id()) else COLOR_DIM,
                         (x - 2, y - 2, SIZE * SCALE + 4, SIZE * SCALE + 4), 2, border_radius=6)

            # прицел: angle в градусах, ось Y экрана смотрит вниз
            rad = math.radians(p.get("angle", 0.0))
            pg.draw.line(s, color, (cx, cy),
                         (cx + math.cos(rad) * 26 * SCALE, cy - math.sin(rad) * 26 * SCALE), 3)

            name = f'{p.get("name", pid)}  {p.get("score", 0)}'
            label = self.small.render(name, True, COLOR_TEXT)
            s.blit(label, (cx - label.get_width() / 2, y - 22))
            self.draw_hp(x, y - 10, p.get("hp", MAX_HP))

    def draw_hp(self, x, y, hp):
        w, h = SIZE * SCALE, 5
        ratio = max(0.0, min(1.0, hp / MAX_HP))
        self.pg.draw.rect(self.screen, (70, 26, 26), (x, y, w, h))
        self.pg.draw.rect(self.screen, COLOR_OK if ratio > 0.3 else COLOR_BAD,
                          (x, y, w * ratio, h))

    def draw_bullets(self, bullets):
        # В снапшоте у пуль нет владельца (только id и координаты), поэтому
        # пули рисуем общим цветом — зато снапшот остаётся маленьким.
        for b in bullets:
            self.pg.draw.circle(self.screen, COLOR_BULLET,
                                (b["x"] * SCALE, b["y"] * SCALE), int(4 * SCALE))

    def my_id(self):
        """Кто я в этом матче (чтобы подсветить своего игрока)."""
        return getattr(self.sess, "my_id", None)

    def draw_hud(self, view):
        s = self.screen
        if self.mode == "host":
            connected = self.sess.is_connected
            self.text(f"Хост  |  порт {self.port}  |  {self.status}",
                      10, VIEW_H - 26, COLOR_OK if connected else COLOR_WARN)
        elif self.mode == "client":
            self.text(f"Гость  |  {self.ip}:{self.port}  |  {self.status}",
                      10, VIEW_H - 26,
                      COLOR_OK if self.sess.is_connected else COLOR_WARN)
        else:
            self.text("Локальный матч на одной машине", 10, VIEW_H - 26, COLOR_OK)

        if self.show_hud:
            self.draw_metrics()

        if self.match_over:
            score = ""
            if view:
                for pid, p in (view.get("players") or {}).items():
                    if str(pid) == str(self.winner_id):
                        score = f" ({p.get('score', 0)} побед)"
            self.draw_center(f"Победил игрок {self.winner_id}{score}",
                             "R — новый матч" if self.mode != "client" else "Ждите: матч сбросит хост")
        elif self.mode == "host" and not self.sess.is_connected:
            self.draw_center("Ожидание второго игрока",
                             f"На другой машине: python main_pygame.py --connect {local_ip()}")

    def draw_metrics(self):
        rows = [f"кадров/с {self._fps:5.1f}"]
        if self.mode == "host":
            rows.append(f"тиков/с {self.sess.tick_hz:5.1f} из {TICK_RATE}")
            rows.append(f"снапшотов отправлено {self.sess.snapshots_sent}, "
                        f"{self.sess.bytes_sent // 1024} КБ")
            if self.sess.bad_messages:
                rows.append(f"битых сообщений {self.sess.bad_messages}")
        elif self.mode == "client":
            sync = self.sess.sync
            rows.append(f"снапшотов/с {sync.snapshot_rate:4.1f}  джиттер {sync.jitter * 1000:5.1f} мс")
            rows.append(f"интерполяция {sync.interp_delay * 1000:5.0f} мс  пропусков {sync.stalls}")
            rows.append(f"RTT {sync.rtt.last:5.1f} мс (ср {sync.rtt.avg:4.1f})  "
                        f"ошибка предсказания {sync.pred_err:4.1f} px")
            rows.append(f"предсказано тиков {sync.ticks_predicted}, сверок {sync.reconcile_count}")
        else:
            rows.append(f"тиков/с {self.sess.tick_hz:5.1f} из {TICK_RATE}")

        for i, row in enumerate(rows):
            self.text(row, 10, 8 + i * 18, COLOR_INFO)

        self.text("H — метрики   R — новый матч   ESC — выход",
                  VIEW_W - 320, VIEW_H - 26, COLOR_DIM)

    def text(self, string, x, y, color):
        self.screen.blit(self.small.render(string, True, color), (x, y))

    def draw_center(self, title, hint=""):
        t = self.big.render(title, True, COLOR_TEXT)
        h = self.small.render(hint, True, COLOR_DIM)
        self.screen.blit(t, (VIEW_W / 2 - t.get_width() / 2, VIEW_H / 2 - 60))
        self.screen.blit(h, (VIEW_W / 2 - h.get_width() / 2, VIEW_H / 2))

    # ---------- метрики ----------

    def log_metrics(self, dt):
        self._metrics_timer += dt
        if self._metrics_timer < 1.0:
            return
        row = {
            "t": round(time.perf_counter() - self._start, 2),
            "fps": self._fps,
            "tick_hz": getattr(self.sess, "tick_hz", 0.0),
            "snap_hz": self.sess.sync.snapshot_rate if self.mode == "client" else 0.0,
            "rtt_ms": self.sess.sync.rtt.last if self.mode == "client" else 0.0,
            "interp_ms": self.sess.sync.interp_delay * 1000 if self.mode == "client" else 0.0,
            "jitter_ms": self.sess.sync.jitter * 1000 if self.mode == "client" else 0.0,
            "stalls": self.sess.sync.stalls if self.mode == "client" else 0,
            "err_px": self.sess.sync.pred_err if self.mode == "client" else 0.0,
        }
        self.metrics.write(row)
        self._metrics_timer = 0.0

    # ---------- главный цикл ----------

    def run(self):
        last = time.perf_counter()
        while self.running:
            frame_start = time.perf_counter()
            dt = min(frame_start - last, 0.1)
            last = frame_start

            for event in self.pg.event.get():
                if event.type == self.pg.QUIT:
                    self.running = False
                else:
                    self.handle_key(event)

            if self._connect_state == "connecting" and self._connect_thread is None:
                self._start_connect()

            self.update(dt)
            self.draw()

            self._frames += 1
            self._fps_window += dt
            if self._fps_window >= 0.5:
                self._fps = self._frames / self._fps_window
                self._frames = 0
                self._fps_window = 0.0
            self.log_metrics(dt)

            delay = self.frame_interval * 1000 - (time.perf_counter() - frame_start) * 1000
            self.clock.tick(max(0, delay))
        self.quit()

    def quit(self):
        self.sess.stop()
        self.metrics.close()
        self.pg.quit()


_LOCAL_IP = None


def local_ip() -> str:
    """IP этой машины в локальной сети — чтобы сказать его второму игроку.

    Спрашиваем один раз и запоминаем: запрос маршрута дешёвый, но вызывать его
    каждый кадр не стоит.
    """
    global _LOCAL_IP
    if _LOCAL_IP is not None:
        return _LOCAL_IP
    import socket
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))   # пакет никуда не уходит, только спрашиваем маршрут
        _LOCAL_IP = sock.getsockname()[0]
        sock.close()
    except OSError:
        _LOCAL_IP = "127.0.0.1"
    return _LOCAL_IP


def work_dir() -> str:
    """Папка рядом с запускателем: туда пишем метрики и отчёты о падении.

    В собранном .exe __file__ указывает внутрь временного архива PyInstaller,
    поэтому для записи берём путь к самому exe.
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def logs_dir() -> str:
    path = os.path.join(work_dir(), "logs")
    os.makedirs(path, exist_ok=True)
    return path


def crash_report(exc: BaseException) -> str:
    """Падение игры без консоли: сохраняем трейс и показываем его пользователю.

    Игрок, запустивший .exe двойным щелчком, при ошибке увидел бы просто
    закрывшееся окно. Вместо этого - сообщение и файл с деталями.
    """
    import traceback
    path = os.path.join(logs_dir(), f"crash_{time.strftime('%Y%m%d-%H%M%S')}.txt")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(traceback.format_exc())
    except OSError:
        path = "не удалось записать файл"
    text = f"Игра завершилась из-за ошибки:\n\n{exc}\n\nПодробности: {path}"
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "DOTA Mini Arena", 0x10)
    except Exception:                                # noqa: BLE001 - консоли может не быть
        print(text)
    return path


# ==================== ПРОВЕРКА БЕЗ ЗАПУСКА ОКНА ====================

def selfcheck(verbose=True) -> bool:
    """Самопроверка: мир, протокол, интерполяция, предсказание.

    Ни окна, ни сокетов — работает и на машине без pygame, чтобы можно было
    проверить проект хоть где.
    """
    ok = True

    def report(name, passed, note=""):
        nonlocal ok
        ok = ok and passed
        if verbose:
            print(f"  [{'OK ' if passed else 'FAIL'}] {name} {note}")

    # 1. мир считает ровно TICK_RATE шагов в секунду и не зависит от часов
    world = World()
    pid = world.add_player("A")
    other = world.add_player("B")
    for _ in range(TICK_RATE):
        world.tick()
    report("мир: 30 тиков за секунду", world.tick_no == TICK_RATE,
           f"(tick_no={world.tick_no})")

    world.set_input(pid, 1, 0)
    x0 = world.players[pid]["x"]
    for _ in range(10):
        world.tick()
    moved = world.players[pid]["x"] - x0
    report("движение: скорость совпадает с правилами",
           abs(moved - SPEED * 10) < 1e-6, f"({moved:.1f} px за 10 тиков)")

    # 2. протокол переживает мусор
    good = decode_safe(encode("state", {"tick": 1}))
    report("протокол: чтение своего сообщения", bool(good) and good["t"] == "state")
    report("протокол: мусор не роняет приём", decode_safe(b"{not json") is None)

    # 3. интерполяция: между двумя снапшотами позиция строго между ними
    sync = ClientSync(my_id=pid)
    snap0 = {"tick": 1, "players": {str(pid): {"x": 0.0, "y": 0.0, "hp": MAX_HP,
                                               "alive": True, "angle": 0.0}}, "bullets": []}
    snap1 = {"tick": 2, "players": {str(pid): {"x": 30.0, "y": 0.0, "hp": MAX_HP,
                                               "alive": True, "angle": 0.0}}, "bullets": []}
    sync.on_snapshot(snap0, 0.0)
    sync.on_snapshot(snap1, TICK)
    sync.buffer.delay = 0.01                  # фиксируем буфер, чтобы проверять математику
    view = sync.buffer.sample(0.01 + TICK / 2)
    x_mid = view["players"][str(pid)]["x"]
    report("интерполяция: середина между снапшотами", abs(x_mid - 15.0) < 1e-6,
           f"(x={x_mid:.1f} из 0..30)")

    # 4. предсказание: своё движение видно до ответа хоста
    sync2 = ClientSync(my_id=7)
    sync2.on_snapshot({"tick": 1, "players": {"7": {"x": 100.0, "y": 100.0, "hp": MAX_HP,
                                                    "alive": True, "angle": 0.0}},
                       "bullets": []}, 0.0)
    before = sync2.pred.x
    sync2.advance(3 * TICK, 1, 0)
    report("предсказание: сдвиг без ответа хоста", sync2.pred.x > before,
           f"({before:.0f} -> {sync2.pred.x:.0f})")

    # 5. сверка: большое расхождение лечится телепортом
    err = sync2.pred.reconcile(before - 500.0, 100.0, 0.0)
    report("сверка: грубое расхождение = телепорт", abs(err) > sync2.pred.SNAP_ERROR)

    if verbose:
        print("Итог:", "всё в порядке" if ok else "есть ошибки")
    return ok


# ==================== ЗАПУСК ====================

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="DOTA Mini Arena (Windows/macOS/Linux)")
    parser.add_argument("--host", action="store_true", help="хост: считать мир и ждать гостя")
    parser.add_argument("--connect", metavar="IP", help="гость: подключиться к хосту")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"порт (по умолчанию {DEFAULT_PORT})")
    parser.add_argument("--name", default="Player", help="имя игрока")
    parser.add_argument("--fps", type=int, default=FRAME_RATE, help="частота кадров отрисовки")
    parser.add_argument("--no-metrics", action="store_true", help="не писать CSV с метриками")
    parser.add_argument("--selfcheck", action="store_true", help="проверить логику без окна и сети")
    parser.add_argument("--print-ip", action="store_true", help="показать IP этой машины и выйти")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    if args.selfcheck:
        return 0 if selfcheck() else 1

    if args.print_ip:
        print(local_ip())
        return 0

    if args.connect and args.host:
        print("Нельзя одновременно --host и --connect")
        return 2

    mode = "client" if args.connect else ("host" if args.host else "local")
    try:
        game = Game(mode, ip=args.connect, port=args.port, name=args.name,
                    metrics=not args.no_metrics, frame_rate=args.fps)
        game.run()
    except Exception as exc:                            # noqa: BLE001
        crash_report(exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

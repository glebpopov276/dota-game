# language: Python, file: shared/session.py
"""Сетевой слой игры: хост-сессия и гостевая сессия.

Слой нарочно не знает ни про графику, ни про pygame: только сокеты, потоки и
классы симуляции/синхронизации из shared. Благодаря этому тесты проверяют
настоящий сетевой код — настоящий listen/accept, настоящий цикл тиков, настоящий
приём снапшотов — не запуская игру и не открывая окно.

Хост:  слушает порт, принимает одного гостя, крутит мир фиксированными тиками и
       каждому кадру шлёт снапшот.
Гость: шлёт ввод, принимает снапшоты, складывает их в буфер интерполяции и
       периодически пингует хост, чтобы мерить задержку.
"""
import socket
import threading
import time
from collections import deque

from shared.protocol import decode_safe, encode
from shared.sync import ClientSync
from shared.world import TICK_RATE, World

DEFAULT_PORT = 5555
PING_INTERVAL = 0.5


def clamp_axis(value) -> int:
    """Ось ввода приходит из сети: приводим к -1/0/1 и не падаем на мусоре."""
    try:
        return max(-1, min(1, int(value)))
    except (TypeError, ValueError):
        return 0


class HostSession:
    """Сервер внутри игрового процесса: мир, тикрейт и один гость."""

    def __init__(self, world=None, port=DEFAULT_PORT, tick_rate=TICK_RATE):
        self.world = world if world is not None else World()
        self.port = port
        self.tick = 1.0 / tick_rate

        self.lock = threading.Lock()
        self.srv = None
        self.conn = None
        self.my_id = None
        self.guest_id = None
        self.host_player_id = None

        self.running = False
        self.peer_left = False
        self.match_end_sent = False
        self.reset_requested = False

        # метрики для HUD и замеров
        self.ticks_done = 0
        self.snapshots_sent = 0
        self.bytes_sent = 0
        self.bad_messages = 0
        self.tick_hz = 0.0

        self._events = deque(maxlen=64)
        self._threads = []

    # ---------- жизненный цикл ----------

    def start(self, player_name="Host"):
        """Забиндить порт и уйти ждать гостя в поток.

        Возвращается сразу: accept блокировал бы интерфейс игры. Ошибку порта
        узнаём через событие error.
        """
        with self.lock:
            self.host_player_id = self.my_id = self.world.add_player(player_name)
        self.running = True
        thread = threading.Thread(target=self._serve, daemon=True, name="host-serve")
        thread.start()
        self._threads.append(thread)
        return self

    def stop(self):
        self.running = False
        for sock in (self.conn, self.srv):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self.conn = None
        self.srv = None

    def poll_events(self):
        """События для основного потока игры: присоединился/отошёл, конец матча."""
        while self._events:
            try:
                yield self._events.popleft()
            except IndexError:
                return

    def emit(self, kind, payload=None):
        self._events.append((kind, payload))

    # ---------- ввод хоста ----------

    def set_local_input(self, dx, dy):
        with self.lock:
            self.world.set_input(self.my_id, clamp_axis(dx), clamp_axis(dy))

    def local_shoot(self) -> bool:
        with self.lock:
            return self.world.shoot(self.my_id)

    def request_reset(self):
        with self.lock:
            self.reset_requested = True
        self.match_end_sent = False

    # ---------- состояние для отрисовки ----------

    def view(self) -> dict:
        """Снимок мира для основного потока.

        Мир мутируется в потоке сервера, поэтому читаем под локом: без этого
        отрисовка может поймать половину старого состояния и половину нового.
        """
        with self.lock:
            return self.world.snapshot()

    @property
    def is_connected(self) -> bool:
        return self.guest_id is not None and not self.peer_left

    # ---------- сервер ----------

    def _serve(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("0.0.0.0", self.port))
            srv.listen(1)
            self.port = srv.getsockname()[1]    # порт 0 = «дай свободный»: запоминаем, какой дали
        except OSError as e:
            srv.close()
            self.emit("error", f"Порт {self.port} занят или недоступен: {e}")
            self.running = False
            return
        self.srv = srv
        print(f"[host] ждём игрока 2 на порту {self.port}")

        try:
            conn, addr = srv.accept()
        except OSError:
            self.emit("error", "ожидание подключения прервано")
            return
        srv.close()
        self.srv = None
        print(f"[host] игрок 2 подключился: {addr}")

        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.conn = conn
        with self.lock:
            self.guest_id = self.world.add_player("Guest")
        try:
            self._send(conn, encode("welcome", {"id": self.guest_id}))
        except OSError:
            self.peer_left = True
            self.emit("disconnected", None)
            return

        self.emit("guest_joined", {"id": self.guest_id, "addr": addr[0]})

        recv_thread = threading.Thread(target=self._recv_loop, args=(conn, self.guest_id),
                                       daemon=True, name="host-recv")
        recv_thread.start()
        self._threads.append(recv_thread)
        self._tick_loop(conn)

    def _send(self, conn, data: bytes):
        conn.sendall(data)
        self.bytes_sent += len(data)
        self.snapshots_sent += 1

    def _tick_loop(self, conn):
        """Фиксированный тикрейт по абсолютным дедлайнам.

        Наивный sleep(tick) после работы даёт тикрейт ниже заданного и дрейф:
        время сна прибавляется к времени тела цикла. Здесь каждый следующий тик
        привязан к моменту времени, поэтому дрейфа нет, а при просадке мир
        пропускает шаг, а не догоняет его серией.
        """
        next_tick = time.perf_counter()
        window_start = next_tick
        window_ticks = 0

        while self.running and not self.peer_left:
            reset_snapshot = None
            with self.lock:
                if self.reset_requested:
                    self.world.reset()
                    self.reset_requested = False
                    self.match_end_sent = False
                    reset_snapshot = self.world.snapshot()   # tick == 0

                self.world.tick()
                snap = self.world.snapshot()

                self.ticks_done += 1
                window_ticks += 1
                now = time.perf_counter()
                if now - window_start >= 1.0:
                    self.tick_hz = window_ticks / (now - window_start)
                    window_start = now
                    window_ticks = 0

                over = snap.get("match_over") and not self.match_end_sent
                if over and not self.match_end_sent:
                    self.match_end_sent = True
                    winner = snap.get("winner_id")

            try:
                if reset_snapshot is not None:
                    # отдельный снапшот с tick == 0: по нему гость понимает,
                    # что мир начался заново, и забывает своё предсказание
                    self._send(conn, encode("state", reset_snapshot))
                self._send(conn, encode("state", snap))
                if over:
                    self._send(conn, encode("match_end", {"winner_id": winner}))
                    self.emit("match_end", winner)
            except OSError:
                break

            next_tick += self.tick
            delay = next_tick - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.perf_counter()      # отстали: пересинхронизация

        self.peer_left = True
        self.emit("disconnected", None)
        print("[host] соединение закрыто")

    def _recv_loop(self, conn, guest_id):
        buf = b""
        while True:
            try:
                chunk = conn.recv(4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                msg = decode_safe(line)
                if msg is None:
                    self.bad_messages += 1
                    print("[host] брошено битое сообщение")
                    continue
                kind = msg["t"]
                payload = msg.get("p", {})

                if kind == "hello":
                    # гость представляется первым сообщением: иначе в мире он
                    # навсегда остаётся безымянным Guest
                    name = str(payload.get("name") or "")[:16].strip()
                    if name:
                        with self.lock:
                            self.world.players[guest_id]["name"] = name
                elif kind == "input":
                    with self.lock:
                        self.world.set_input(guest_id,
                                             clamp_axis(payload.get("dx")),
                                             clamp_axis(payload.get("dy")))
                elif kind == "shoot":
                    with self.lock:
                        self.world.shoot(guest_id)
                elif kind == "reset":
                    with self.lock:
                        self.reset_requested = True
                    self.match_end_sent = False
                    self.emit("reset", None)
                elif kind == "ping":
                    try:
                        conn.sendall(encode("pong", {"c": payload.get("c")}))
                    except OSError:
                        self.peer_left = True
                        return

        with self.lock:
            self.world.remove_player(guest_id)
        self.peer_left = True
        print("[host] игрок 2 отключился")


class ClientSession:
    """Гость: отправляет ввод, принимает снапшоты, мерит задержку."""

    def __init__(self, port=DEFAULT_PORT, ping_interval=PING_INTERVAL, name="Guest"):
        self.port = port
        self.name = name
        self.ping_interval = ping_interval
        self.sock = None
        self.sync = ClientSync()
        self.my_id = None
        self.running = False
        self.peer_left = False
        self.connect_error = ""
        self.bytes_received = 0
        self.bad_messages = 0
        self.pings_sent = 0

        self._lock = threading.Lock()
        self._events = deque(maxlen=64)
        self._next_ping = 0.0
        self._thread = None

    # ---------- соединение ----------

    def connect(self, ip, timeout=6.0):
        """Открыть соединение. Повторять может вызывающий: отбитый SYN не мешает
        хосту, а «проверка порта» помешала бы — это подключение, которое хост
        принял бы вместо настоящего игрока."""
        self.disconnect()
        self.connect_error = ""
        self.peer_left = False
        self.my_id = None
        self.sync.reset()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect((ip, self.port))
            sock.settimeout(None)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as e:
            sock.close()
            self.connect_error = str(e)
            return False

        self.sock = sock
        self.running = True
        self.send(encode("hello", {"name": self.name}))
        self._thread = threading.Thread(target=self._recv_loop, daemon=True, name="client-recv")
        self._thread.start()
        return True

    def disconnect(self):
        self.running = False
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    stop = disconnect

    @property
    def is_connected(self) -> bool:
        return self.sock is not None and not self.peer_left

    def poll_events(self):
        while self._events:
            try:
                yield self._events.popleft()
            except IndexError:
                return

    def emit(self, kind, payload=None):
        self._events.append((kind, payload))

    # ---------- отправка ----------

    def send(self, data: bytes) -> bool:
        if self.sock is None:
            return False
        try:
            self.sock.sendall(data)
            return True
        except OSError:
            self.peer_left = True
            self.emit("disconnected", None)
            return False

    def send_input(self, dx, dy) -> bool:
        return self.send(encode("input", {"dx": clamp_axis(dx), "dy": clamp_axis(dy)}))

    def send_shoot(self) -> bool:
        return self.send(encode("shoot", {}))

    def send_reset(self) -> bool:
        return self.send(encode("reset", {}))

    def maybe_ping(self, now=None):
        """Пинг раз в ping_interval: по ответу считаем RTT до хоста."""
        now = time.perf_counter() if now is None else now
        if now < self._next_ping:
            return False
        self._next_ping = now + self.ping_interval
        self.pings_sent += 1
        return self.send(encode("ping", {"c": self.sync.stamp_ping()}))

    # ---------- приём ----------

    def _recv_loop(self):
        buf = b""
        sock = self.sock          # поток живёт своей жизнью: сокет берём один раз,
        while self.running:       # иначе disconnect() обвалит поток на self.sock=None
            try:
                chunk = sock.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            self.bytes_received += len(chunk)
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                msg = decode_safe(line)
                if msg is None:
                    self.bad_messages += 1
                    print("[client] брошено битое сообщение")
                    continue
                self.on_message(msg["t"], msg.get("p", {}), time.perf_counter())

        self.peer_left = True
        self.emit("disconnected", None)
        print("[client] хост отключился")

    def on_message(self, kind, payload, now):
        if kind == "welcome":
            self.my_id = payload.get("id")
            self.sync.my_id = self.my_id
            self.emit("welcome", self.my_id)
        elif kind == "state":
            with self._lock:
                self.sync.on_snapshot(payload, now)
        elif kind == "pong":
            self.sync.on_pong(payload.get("c"), now)
        elif kind == "match_end":
            self.emit("match_end", payload.get("winner_id"))

    # ---------- состояние для отрисовки ----------

    def view(self, now=None):
        """Кадр для отрисовки: интерполяция + своё предсказание."""
        now = time.perf_counter() if now is None else now
        with self._lock:
            return self.sync.view(now)

    def latest(self):
        with self._lock:
            return self.sync.latest()

    def advance(self, dt, dx, dy):
        """Прокрутить локальное предсказание на dt секунд."""
        with self._lock:
            self.sync.advance(dt, dx, dy)

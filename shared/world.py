# language: Python, file: shared/world.py
"""Игровая логика PvP-режима.

Главное правило: симуляция живёт только на хосте и считается только тиками.
Внутри tick() нет обращения к wall-clock (time.time()) — время мира это номер
тика. Иначе «фиксированный тикрейт» был бы обманкой: при просадке кадров
кулдауны и время жизни пуль текли бы быстрее, чем мир делает шаги, а результат
симуляции зависел бы от того, как быстро работает машина.

Те же самые правила движения (step_position, turn_toward) использует
предсказание на клиенте (shared/sync.py), поэтому картинка у игрока сходится
с тем, что посчитал хост.
"""
import math

# --- темп симуляции ---
TICK_RATE = 30            # Гц: сколько шагов мира делает хост в секунду


def ticks(seconds: float) -> int:
    """Перевод секунд в тики: константы в коде остаются человекочитаемыми."""
    return int(round(seconds * TICK_RATE))


# --- размеры и правила ---
W, H = 800, 600
SPEED = 5                 # px за тик
SIZE = 32
BULLET_SPEED = 12         # px за тик
BULLET_SIZE = 8
BULLET_LIFE = 2.0         # сек
SHOOT_COOLDOWN = 0.3      # сек
MAX_HP = 100
DAMAGE = 20
RESPAWN_TIME = 2.0        # сек
SCORE_TO_WIN = 5
TURN_SPEED = 0.2          # доля оставшегося угла за тик

BULLET_LIFE_T = ticks(BULLET_LIFE)
SHOOT_COOLDOWN_T = ticks(SHOOT_COOLDOWN)
RESPAWN_T = ticks(RESPAWN_TIME)

DIAGONAL_K = 1 / math.sqrt(2)   # диагональ не быстрее движения по оси


def step_position(x, y, dx, dy, speed=SPEED, size=SIZE):
    """Один шаг движения с ограничением по полю.

    Используется и хостом, и предсказанием клиента: правило должно быть
    буквально одно, иначе предсказание будет расходиться с сервером.
    """
    dx = max(-1, min(1, int(dx)))
    dy = max(-1, min(1, int(dy)))
    k = DIAGONAL_K if dx and dy else 1.0
    nx = x + dx * speed * k
    ny = y + dy * speed * k
    return max(0, min(W - size, nx)), max(0, min(H - size, ny))


def target_angle_for(dx, dy):
    """Куда должен смотреть игрок при таком вводе (None — ввод нулевой)."""
    if dx == 0 and dy == 0:
        return None
    return -math.degrees(math.atan2(dy, dx))


def turn_toward(angle, target, rate=TURN_SPEED):
    """Плавный поворот: за тик проворачиваем долю rate от остатка угла."""
    diff = target - angle
    while diff > 180:
        diff -= 360
    while diff < -180:
        diff += 360
    return angle + diff * rate


class World:
    """Состояние мира PvP-матча. Мутируется только из потока сервера под локом."""

    def __init__(self):
        self.players = {}
        self.bullets = []
        self.next_id = 1
        self.next_bullet_id = 1
        self.match_over = False
        self.winner_id = None
        self.tick_no = 0

    # ---------- игроки ----------

    def add_player(self, name: str = None) -> int:
        pid = self.next_id
        self.next_id += 1
        self.players[pid] = {
            "x": float(W // 2 + (pid - 1) * 60 - 60),
            "y": float(H // 2),
            "dx": 0,
            "dy": 0,
            "dir_x": 1,
            "dir_y": 0,
            "angle": 0.0,
            "target_angle": 0.0,
            "hp": MAX_HP,
            "alive": True,
            "respawn_at": 0,          # номер тика респауна
            "last_shot": -999,        # номер тика последнего выстрела
            "score": 0,
            "name": name or f"P{pid}",
        }
        return pid

    def remove_player(self, pid: int):
        self.players.pop(pid, None)

    def reset(self):
        """Новый матч на тех же игроках. Тики обнуляем — клиент по этому
        понимает, что мир перезапустился, и сбрасывает своё предсказание."""
        self.match_over = False
        self.winner_id = None
        self.bullets = []
        self.tick_no = 0
        for pid, p in self.players.items():
            p["hp"] = MAX_HP
            p["alive"] = True
            p["score"] = 0
            p["x"] = float(W // 2 + (pid - 1) * 60 - 60)
            p["y"] = float(H // 2)
            p["dx"] = 0
            p["dy"] = 0
            p["respawn_at"] = 0
            p["last_shot"] = -999
            p["angle"] = 0.0
            p["target_angle"] = 0.0

    # ---------- ввод ----------

    def set_input(self, pid: int, dx: int, dy: int):
        if pid not in self.players:
            return
        p = self.players[pid]
        if self.match_over:
            p["dx"] = 0
            p["dy"] = 0
            return
        p["dx"] = max(-1, min(1, int(dx)))
        p["dy"] = max(-1, min(1, int(dy)))
        target = target_angle_for(p["dx"], p["dy"])
        if target is not None:
            length = math.hypot(p["dx"], p["dy"])
            p["dir_x"] = p["dx"] / length
            p["dir_y"] = p["dy"] / length
            p["target_angle"] = target

    def shoot(self, pid: int) -> bool:
        """True, если выстрел получился (кулдаун ещё не прошёл — False)."""
        if self.match_over:
            return False
        p = self.players.get(pid)
        if not p or not p["alive"]:
            return False
        if self.tick_no - p["last_shot"] < SHOOT_COOLDOWN_T:
            return False
        p["last_shot"] = self.tick_no
        rad = math.radians(p["angle"])
        self.bullets.append({
            "id": self.next_bullet_id,
            "owner": pid,
            "x": p["x"] + SIZE / 2,
            "y": p["y"] + SIZE / 2,
            "vx": math.cos(rad) * BULLET_SPEED,
            "vy": -math.sin(rad) * BULLET_SPEED,
            "born": self.tick_no,
        })
        self.next_bullet_id += 1
        return True

    # ---------- шаг симуляции ----------

    def tick(self):
        if self.match_over:
            return
        self.tick_no += 1

        for p in self.players.values():
            if not p["alive"]:
                if self.tick_no >= p["respawn_at"]:
                    p["alive"] = True
                    p["hp"] = MAX_HP
                    p["x"] = float(W // 2)
                    p["y"] = float(H // 2)
                continue

            p["x"], p["y"] = step_position(p["x"], p["y"], p["dx"], p["dy"])
            p["angle"] = turn_toward(p["angle"], p["target_angle"])

        alive_bullets = []
        for b in self.bullets:
            if self.tick_no - b["born"] > BULLET_LIFE_T:
                continue

            b["x"] += b["vx"]
            b["y"] += b["vy"]

            if b["x"] < -20 or b["x"] > W + 20 or b["y"] < -20 or b["y"] > H + 20:
                continue

            hit = False
            for pid, p in self.players.items():
                if pid == b["owner"] or not p["alive"]:
                    continue
                if (p["x"] <= b["x"] <= p["x"] + SIZE and
                        p["y"] <= b["y"] <= p["y"] + SIZE):
                    p["hp"] -= DAMAGE
                    hit = True
                    if p["hp"] <= 0:
                        p["hp"] = 0
                        p["alive"] = False
                        p["respawn_at"] = self.tick_no + RESPAWN_T

                        killer = self.players.get(b["owner"])
                        if killer:
                            killer["score"] += 1
                            if killer["score"] >= SCORE_TO_WIN:
                                self.match_over = True
                                self.winner_id = b["owner"]
                    break

            if not hit:
                alive_bullets.append(b)

        self.bullets = alive_bullets

    # ---------- снапшот ----------

    def snapshot(self) -> dict:
        """Состояние для отправки гостю и для отрисовки.

        id пуль передаём специально: без них клиент не может сопоставить пули
        в двух соседних снапшотах и интерполировать их положение.
        """
        return {
            "tick": self.tick_no,
            "players": {
                str(pid): {
                    "x": p["x"], "y": p["y"], "name": p["name"],
                    "hp": p["hp"], "alive": p["alive"],
                    "score": p["score"],
                    "angle": p["angle"],
                }
                for pid, p in self.players.items()
            },
            "bullets": [
                {"i": b["id"], "x": b["x"], "y": b["y"]}
                for b in self.bullets
            ],
            "match_over": self.match_over,
            "winner_id": self.winner_id,
        }

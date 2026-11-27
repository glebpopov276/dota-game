# language: Python, file: shared/sync.py
"""Клиентская синхронизация: интерполяция снапшотов и предсказание ввода.

Хост шлёт состояние 30 раз в секунду, а клиент рисует 60 кадров в секунду и
живёт с сетевой задержкой. Без двух приёмов картинка была бы дерганой:

1. Интерполяция. Клиент хранит последние снапшоты с метками времени приёма и
   рисует не последний, а состояние на момент «сейчас минус буфер» — между двумя
   соседними снапшотами есть между чем интерполировать.
2. Предсказание ввода. Свой игрок двигается мгновенно, по локальному вводу, а
   снапшоты хоста только подтягивают предсказание к правильному состоянию.
"""
import math
import time
from collections import deque

from shared.world import (
    SPEED,
    TICK_RATE,
    step_position,
    target_angle_for,
    turn_toward,
)

# Буфер интерполяции: рисуем на столько секунд в прошлое, чтобы между
# снапшотами всегда оставалась пара для интерполяции. Размер буфера считаем из
# фактических интервалов приёма: среднее + запас на джиттер. На чистом LAN это
# почти один интервал (минимальная задержка), под Wi-Fi буфер растёт сам.
INTERP_MIN_DELAY = 0.04
INTERP_MAX_DELAY = 0.20
INTERP_JITTER_K = 2.0           # во сколько СКО интервалов оценивается запас
BUFFER_MAX = 12             # снапшотов храним не больше

MAX_CATCHUP_TICKS = 8       # сколько тиков докручиваем при сверке предсказания


def lerp(a, b, t):
    return a + (b - a) * t


def lerp_angle(a, b, t):
    """Интерполяция угла по кратчайшей дуге (иначе через 359° -> 1°)."""
    diff = b - a
    while diff > 180:
        diff -= 360
    while diff < -180:
        diff += 360
    return a + diff * t


def ticks_between(t0, t1):
    """Сколько тиков симуляции помещается в промежуток времени."""
    return max(0, int((t1 - t0) * TICK_RATE))


def _interpolate_points(list0, list1, t):
    """Сглаживание позиции для списков (пули, боты).

    Пули сопоставляем по id: без идентификатора непонятно, какая пуля в новом
    снапшоте продолжает какую из старого, и картинка прыгала бы.
    """
    keyed = all("i" in o for o in list0) and all("i" in o for o in list1)
    out = []
    if keyed:
        by_id = {o["i"]: o for o in list1}
        taken = set()
        for o0 in list0:
            o1 = by_id.get(o0["i"])
            if o1 is None:
                continue                    # объект исчез: пуля сгорела или попала
            merged = dict(o1)
            merged["x"] = lerp(o0["x"], o1["x"], t)
            merged["y"] = lerp(o0["y"], o1["y"], t)
            out.append(merged)
            taken.add(o0["i"])
        for o1 in list1:                    # новые объекты — берём как есть
            if o1["i"] not in taken:
                out.append(dict(o1))
        return out

    # Идентификаторов нет — сопоставляем по порядку в списке.
    for i, o0 in enumerate(list0):
        if i >= len(list1):
            break
        o1 = list1[i]
        merged = dict(o1)
        merged["x"] = lerp(o0["x"], o1["x"], t)
        merged["y"] = lerp(o0["y"], o1["y"], t)
        out.append(merged)
    out.extend(dict(o) for o in list1[len(list0):])
    return out


def _interpolate_players(p0, p1, t):
    out = {}
    for pid, o1 in p1.items():
        merged = dict(o1)
        o0 = p0.get(pid)
        if o0 is not None and o0.get("alive") and o1.get("alive"):
            merged["x"] = lerp(o0["x"], o1["x"], t)
            merged["y"] = lerp(o0["y"], o1["y"], t)
            if "angle" in o0 and "angle" in o1:
                merged["angle"] = lerp_angle(o0["angle"], o1["angle"], t)
        out[pid] = merged
    return out


def interpolate(s0, s1, t):
    """Смесь двух снапшотов: 0.0 — это s0, 1.0 — это s1."""
    if s0 is None or s1 is None:
        return dict(s0 or s1 or {})
    out = dict(s1)
    out["players"] = _interpolate_players(s0.get("players", {}), s1.get("players", {}), t)
    for key in ("bullets", "enemies", "enemy_bullets"):
        if key in s0 or key in s1:
            out[key] = _interpolate_points(s0.get(key, []), s1.get(key, []), t)
    out["alpha"] = t
    return out


class SnapshotBuffer:
    """Последние снапшоты хоста с метками времени приёма + выдача интерполяции."""

    def __init__(self):
        self._buf = deque(maxlen=BUFFER_MAX)     # [(t_local, snapshot)]
        self._gaps = deque(maxlen=24)            # интервалы между приёмами
        self._last_t = None
        self.delay = 2 / TICK_RATE
        self.received = 0
        self.stalls = 0     # сколько раз рисовали последний снапшот (не хватило пары)

    def reset(self):
        self._buf.clear()
        self._gaps.clear()
        self._last_t = None

    def push(self, snapshot: dict, now: float):
        if self._last_t is not None:
            gap = now - self._last_t
            if 0 < gap < 1.0:                   # провал на секунду — не джиттер, а stall
                self._gaps.append(gap)
            elif gap >= 1.0:
                self._buf.clear()               # мир стоял — старое не интерполируем
        self._last_t = now
        self._buf.append((now, snapshot))
        self.received += 1
        self._update_delay()

    def _update_delay(self):
        """Буфер подстраиваем под реальную сеть.

        Формула «средний интервал + 2 средних квадратичных отклонения»: если
        снапшоты приходят ровно (кабель, loopback), буфер почти равен одному
        интервалу и задержка минимальна; если по Wi-Fi половина пакетов
        опаздывает, СКО растёт и буфер сам удлиняется, чтобы картинка не
        подёргивалась.
        """
        if len(self._gaps) < 6:
            return
        avg = sum(self._gaps) / len(self._gaps)
        var = sum((g - avg) ** 2 for g in self._gaps) / len(self._gaps)
        target = avg + INTERP_JITTER_K * (var ** 0.5)
        self.delay = min(INTERP_MAX_DELAY, max(INTERP_MIN_DELAY, target))

    def latest(self):
        return self._buf[-1][1] if self._buf else None

    def avg_gap(self) -> float:
        """Средний интервал между приёмами снапшотов, сек (0 — данных нет)."""
        if not self._gaps:
            return 0.0
        return sum(self._gaps) / len(self._gaps)

    @property
    def jitter(self) -> float:
        """СКО интервалов: насколько неровно приходят снапшоты, сек."""
        if len(self._gaps) < 2:
            return 0.0
        avg = sum(self._gaps) / len(self._gaps)
        var = sum((g - avg) ** 2 for g in self._gaps) / len(self._gaps)
        return var ** 0.5

    def sample(self, now: float):
        """Состояние на момент now - delay. None, если ни одного снапшота нет."""
        if not self._buf:
            return None
        render_t = now - self.delay

        # Старьё выкидываем, но один предок остаётся — он нужен для пары.
        while len(self._buf) > 2 and self._buf[1][0] < render_t:
            self._buf.popleft()

        if len(self._buf) == 1 or render_t <= self._buf[0][0]:
            return interpolate(self._buf[0][1], self._buf[0][1], 0.0)

        for i in range(len(self._buf) - 1):
            t0, s0 = self._buf[i]
            t1, s1 = self._buf[i + 1]
            if t0 <= render_t <= t1:
                alpha = 0.0 if t1 == t0 else (render_t - t0) / (t1 - t0)
                return interpolate(s0, s1, alpha)

        self.stalls += 1                 # сеть молчит дольше буфера — рисуем последнее
        return interpolate(self._buf[-1][1], self._buf[-1][1], 1.0)


class PredictedPlayer:
    """Предсказание ввода для своего игрока.

    Позиция своего корабля приходит от хоста с задержкой (минимум один ход до
    хоста и обратно), и без предсказания корабль догонял бы картинку рывками, а
    управление ощущалось «ватным». Поэтому клиент сам ведёт мини-симуляцию
    своего игрока — по тем же step_position/turn_toward, что и хост, — а
    снапшоты хоста лишь подтягивают её к авторитетному состоянию.
    """

    SNAP_ERROR = 24.0     # px: ошибка больше — телепорт, меньше — сглаживаем
    SMOOTH = 0.30         # доля ошибки, которую убираем за сверку

    def __init__(self, speed=SPEED):
        self.speed = speed
        self.x = None
        self.y = None
        self.angle = 0.0
        self.target_angle = 0.0
        self.dx = 0
        self.dy = 0
        self.synced = False
        self.error_px = 0.0

    def snap_to(self, x, y, angle=0.0):
        self.x = float(x)
        self.y = float(y)
        self.angle = float(angle or 0.0)
        self.target_angle = self.angle
        self.synced = True
        self.error_px = 0.0

    def tick(self, dx, dy):
        """Один шаг локальной симуляции. Вызывать строго с тикрейтом хоста."""
        self.dx = max(-1, min(1, int(dx)))
        self.dy = max(-1, min(1, int(dy)))
        if self.x is None:
            return
        self.x, self.y = step_position(self.x, self.y, self.dx, self.dy, self.speed)
        self._turn()

    def _turn(self):
        """Поворот как на хосте: цель держится и после того, как клавишу отпустили."""
        target = target_angle_for(self.dx, self.dy)
        if target is not None:
            self.target_angle = target
        self.angle = turn_toward(self.angle, self.target_angle)

    def reconcile(self, x, y, angle, ticks_ahead=0) -> float:
        """Подтянуть предсказание к снапшоту хоста, вернув величину расхождения.

        ticks_ahead — тики, которые хост ещё не успел применить к присланной
        позиции. За них докручиваем движение текущим вводом: без этого каждое
        подтверждение отбрасывало бы корабль на пару пикселей назад.
        """
        if self.x is None:
            self.snap_to(x, y, angle)
            return 0.0

        tx, ty = float(x), float(y)
        ta = float(angle or 0.0)
        for _ in range(max(0, min(MAX_CATCHUP_TICKS, int(ticks_ahead)))):
            tx, ty = step_position(tx, ty, self.dx, self.dy, self.speed)
            target = target_angle_for(self.dx, self.dy)
            if target is not None:
                self.target_angle = target
            ta = turn_toward(ta, self.target_angle)

        err = math.hypot(tx - self.x, ty - self.y)
        self.error_px = err

        if err > self.SNAP_ERROR:
            # Телепорт: смерть и респаун, рестарт матча или грубое расхождение.
            self.snap_to(tx, ty, ta)
        else:
            self.x += (tx - self.x) * self.SMOOTH
            self.y += (ty - self.y) * self.SMOOTH
            self.angle = lerp_angle(self.angle, ta, self.SMOOTH)
        return err


class RttMeter:
    """Задержка до хоста по обмену ping -> pong.

    Метку ставим своим perf_counter и сравниваем с собой же, поэтому синхронизации
    часов между машинами не требуется: хост только возвращает метку обратно.
    """

    def __init__(self, maxlen=600):
        self.samples = deque(maxlen=maxlen)
        self.last = 0.0
        self.sent = 0
        self.answered = 0

    def stamp(self) -> float:
        self.sent += 1
        return time.perf_counter()

    def on_pong(self, stamp, now=None):
        if stamp is None:
            return
        now = time.perf_counter() if now is None else now
        try:
            rtt = (now - float(stamp)) * 1000.0
        except (TypeError, ValueError):
            return
        if 0 <= rtt < 5000:
            self.samples.append(rtt)
            self.last = rtt
            self.answered += 1

    @property
    def avg(self):
        return sum(self.samples) / len(self.samples) if self.samples else 0.0

    @property
    def min(self):
        return min(self.samples) if self.samples else 0.0

    @property
    def max(self):
        return max(self.samples) if self.samples else 0.0


class ClientSync:
    """Клиентская синхронизация целиком: буфер, предсказание, метрики качества.

    Класс собирает вместе то, что было размазано по коду игры: приём снапшотов,
    интерполяцию, локальное предсказание своего игрока и сверку с хостом. У него
    нет ни графического кода, ни сокетов — поэтому вся плавность проверяется
    тестом без запуска игры.
    """

    MAX_STEPS_PER_FRAME = 5

    def __init__(self, my_id=None, speed=SPEED):
        self.my_id = my_id
        self.buffer = SnapshotBuffer()
        self.pred = PredictedPlayer(speed=speed)
        self.rtt = RttMeter()

        self.reconciled_tick = -1
        self.reconcile_count = 0
        self.ticks_predicted = 0
        self.pred_err = 0.0

        self._accum = 0.0
        self._latest = None
        self._latest_time = 0.0

    # ---------- сеть -> синхронизация ----------

    def reset(self):
        self.buffer.reset()
        self.pred = PredictedPlayer(speed=self.pred.speed)
        self.reconciled_tick = -1
        self.reconcile_count = 0
        self.ticks_predicted = 0
        self.pred_err = 0.0
        self._accum = 0.0
        self._latest = None
        self._latest_time = 0.0

    def stamp_ping(self) -> float:
        return self.rtt.stamp()

    def on_pong(self, stamp, now=None):
        self.rtt.on_pong(stamp, now)

    def on_snapshot(self, snapshot: dict, now: float):
        """Принятый снапшот: в буфер, и сверить предсказание своего игрока."""
        if snapshot.get("tick") == 0:
            # мир перезапустили: старое предсказание против нового матча
            self.buffer.reset()
            self.pred = PredictedPlayer(speed=self.pred.speed)
            self.reconciled_tick = -1

        self.buffer.push(snapshot, now)
        self._latest = snapshot
        self._latest_time = now

        tick = snapshot.get("tick")
        if self.my_id is None or tick is None or tick == self.reconciled_tick:
            return
        me = (snapshot.get("players") or {}).get(str(self.my_id))
        if me is None:
            return

        self.reconciled_tick = tick
        self.reconcile_count += 1
        if not self.pred.synced:
            self.pred.snap_to(me["x"], me["y"], me.get("angle", 0.0))
        else:
            self.pred_err = self.pred.reconcile(me["x"], me["y"], me.get("angle", 0.0),
                                                ticks_between(self._latest_time, now))

    # ---------- кадры ----------

    def advance(self, dt, dx, dy):
        """Крутить предсказание строго тиками хоста, сколько бы кадров ни прошло."""
        self.dx_now, self.dy_now = dx, dy
        self._accum += dt
        steps = 0
        while self._accum >= 1 / TICK_RATE and steps < self.MAX_STEPS_PER_FRAME:
            self.pred.tick(dx, dy)
            self.ticks_predicted += 1
            self._accum -= 1 / TICK_RATE
            steps += 1
        if steps >= self.MAX_STEPS_PER_FRAME:
            self._accum = 0.0            # надолго отстали — не разгоняем симуляцию

    def view(self, now: float):
        """Кадр для отрисовки: интерполированный мир, где свой игрок — предсказание."""
        snap = self.buffer.sample(now)
        if snap is None:
            return None
        if self.pred.synced and self.pred.x is not None and self.my_id is not None:
            me = snap.get("players", {}).get(str(self.my_id))
            if me is not None and me.get("alive"):
                me["x"] = self.pred.x
                me["y"] = self.pred.y
                me["angle"] = self.pred.angle
        return snap

    def latest(self):
        return self._latest

    # ---------- метрики ----------

    @property
    def interp_delay(self):
        return self.buffer.delay

    @property
    def snapshot_rate(self) -> float:
        """Как часто приходят снапшоты хоста, Гц."""
        gap = self.buffer.avg_gap()
        return 1.0 / gap if gap > 0 else 0.0

    @property
    def jitter(self) -> float:
        return self.buffer.jitter

    @property
    def stalls(self):
        return self.buffer.stalls

    @property
    def received(self):
        return self.buffer.received

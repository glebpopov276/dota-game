# language: Python, file: tools/net_probe.py
"""Замер качества сети и плавности картинки — без запуска игры.

Инструмент поднимает хоста и гостя в одном процессе (настоящие сокеты, настоящий
цикл тиков), крутит кадры с частотой 60 Гц и считает:

  • фактический тикрейт мира на хосте;
  • частоту прихода снапшотов, джиттер и размер буфера интерполяции;
  • задержку round trip;
  • долю «стоячих» кадров и неровность движения — с интерполяцией и без неё.

Последние два пункта и есть доказательство, что интерполяция нужна: без неё
чужой игрок при 30 Гц мира и 60 Гц экрана стоит на месте в каждом втором кадре.

Запуск:  python tools/net_probe.py --seconds 10
Результат: таблица в консоли + CSV в logs/probe_<метка>.csv
"""
import argparse
import csv
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.session import ClientSession, HostSession     # noqa: E402
from shared.world import SPEED, TICK_RATE, W, SIZE, World  # noqa: E402

FRAME = 1 / 60
TARGET_SPEED = SPEED * TICK_RATE     # px/с: с какой скоростью игрок едет в мире
LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")


def wait_for(predicate, timeout=8.0, step=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def bounce(host):
    """Держим игрока хоста в движении вдоль поля, направление меняем от стены."""
    with host.lock:
        x = host.world.players[host.my_id]["x"]
    if x > W - SIZE - 10:
        host.set_local_input(-1, 0)
    elif x < 10:
        host.set_local_input(1, 0)


def motion_quality(samples, target_speed):
    """По последовательности (t, x) считаем долю стоячих кадров и неровность.

    Неровность — разброс между 5-м и 95-м процентильями скорости: медиана и
    «максимум минус минимум» скрывают либо единичный выброс, либо постоянные
    рывки, а нам важно именно то, как часто картинка двигается неровно.
    """
    speeds = []
    for (t0, x0), (t1, x1) in zip(samples, samples[1:]):
        dt = t1 - t0
        if dt > 0:
            speeds.append(abs(x1 - x0) / dt)
    if not speeds:
        return 0.0, 0.0, 0.0
    mean = sum(speeds) / len(speeds)
    standing = sum(1 for s in speeds if s <= 0.05 * target_speed) / len(speeds)
    ordered = sorted(speeds)
    spread = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))] - ordered[int(len(ordered) * 0.05)]
    return standing, spread, mean


def run_probe(seconds, log_name="probe"):
    host = HostSession(World(), port=0).start("ProbeHost")
    if not wait_for(lambda: host.port > 0):
        raise SystemExit("хост не открыл порт")
    client = ClientSession(host.port)
    if not client.connect("127.0.0.1", timeout=5.0):
        raise SystemExit(f"не удалось подключиться: {client.connect_error}")
    assert wait_for(lambda: client.sync.received > 0), "снапшоты не приходят"

    host.set_local_input(1, 0)
    rows = []
    smooth_samples = []          # кадры с интерполяцией
    raw_samples = []             # те же кадры, но «как есть» — без буфера
    started = time.perf_counter()
    window_start = started
    window_frames = 0
    fps = 0.0

    while time.perf_counter() - started < seconds:
        frame_start = time.perf_counter()
        now = frame_start

        bounce(host)
        client.advance(FRAME, 0, 0)
        client.maybe_ping(now)

        view = client.view(now)
        latest = client.latest()
        # первую секунду не считаем: буфер интерполяции ещё наполняется,
        # и первые кадры показали бы то, чего игрок не видит
        if view and latest and frame_start - started > 1.0:
            smooth_samples.append((now, view["players"]["1"]["x"]))
            raw_samples.append((now, latest["players"]["1"]["x"]))

        window_frames += 1
        if frame_start - window_start >= 1.0:
            fps = window_frames / (frame_start - window_start)
            window_start = frame_start
            window_frames = 0
            rows.append({
                "t": round(frame_start - started, 1),
                "fps": round(fps, 1),
                "tick_hz": round(host.tick_hz, 1),
                "ticks_done": host.ticks_done,
                "snapshots_sent": host.snapshots_sent,
                "kbytes_sent": round(host.bytes_sent / 1024, 1),
                "snap_hz": round(client.sync.snapshot_rate, 1),
                "jitter_ms": round(client.sync.jitter * 1000, 2),
                "interp_ms": round(client.sync.interp_delay * 1000, 1),
                "rtt_ms": round(client.sync.rtt.last, 2),
                "stalls": client.sync.stalls,
                "pred_err_px": round(client.sync.pred_err, 2),
            })
        time.sleep(max(0.0, FRAME - (time.perf_counter() - frame_start)))

    duration = time.perf_counter() - started
    result = {
        "seconds": duration,
        "host_ticks": host.world.tick_no,
        "host_tick_hz": host.tick_hz,
        "ticks_expected": TICK_RATE * duration,
        "snapshots_sent": host.snapshots_sent,
        "bytes_sent": host.bytes_sent,
        "snapshots_received": client.sync.received,
        "snap_hz": client.sync.snapshot_rate,
        "jitter_ms": client.sync.jitter * 1000,
        "interp_ms": client.sync.interp_delay * 1000,
        "stalls": client.sync.stalls,
        "rtt_ms": client.sync.rtt.last,
        "rtt_avg_ms": client.sync.rtt.avg,
        "pings": client.sync.rtt.answered,
        "pred_err_px": client.sync.pred_err,
        "reconciles": client.sync.reconcile_count,
        "frames": len(smooth_samples),
        "fps": fps,
    }
    target = TARGET_SPEED
    result["standing_smooth"], result["spread_smooth"], result["speed_smooth"] = \
        motion_quality(smooth_samples, target)
    result["standing_raw"], result["spread_raw"], result["speed_raw"] = \
        motion_quality(raw_samples, target)

    client.disconnect()
    host.stop()

    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, f"{log_name}.csv")
    if rows:
        with open(path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
    result["log"] = path
    return result


def report(r):
    print(f"\nЗамер {r['seconds']:.1f} с, мир {TICK_RATE} Гц, кадры 60 Гц")
    print("-" * 62)
    print(f"{'Тиков мира сыграно':<34}{r['host_ticks']} из {r['ticks_expected']:.0f}")
    print(f"{'Тикрейт хоста':<34}{r['host_tick_hz']:.1f} Гц")
    print(f"{'Снапшотов отправлено / принято':<34}{r['snapshots_sent']} / {r['snapshots_received']}")
    print(f"{'Трафик':<34}{r['bytes_sent'] / 1024:.0f} КБ "
          f"({r['bytes_sent'] / 1024 / r['seconds']:.0f} КБ/с)")
    print(f"{'Частота снапшотов у гостя':<34}{r['snap_hz']:.1f} Гц")
    print(f"{'Джиттер сети':<34}{r['jitter_ms']:.2f} мс")
    print(f"{'Буфер интерполяции':<34}{r['interp_ms']:.0f} мс")
    print(f"{'RTT':<34}{r['rtt_ms']:.2f} мс (среднее {r['rtt_avg_ms']:.2f}, "
          f"{r['pings']} замеров)")
    print(f"{'Пропущенных кадров (stalls)':<34}{r['stalls']}")
    print(f"{'Ошибка предсказания':<34}{r['pred_err_px']:.1f} px "
          f"({r['reconciles']} сверок)")
    print("-" * 62)
    print("Плавность чужого игрока по одним и тем же кадрам:")
    print(f"{'стоячих кадров, без интерполяции':<38}{r['standing_raw'] * 100:.1f}%")
    print(f"{'стоячих кадров, с интерполяцией':<38}{r['standing_smooth'] * 100:.1f}%")
    print(f"{'неровность (95-5 перцентиль), без неё':<38}{r['spread_raw']:.0f} px/с")
    print(f"{'неровность (95-5 перцентиль), с ней':<38}{r['spread_smooth']:.0f} px/с")
    print(f"{'средняя скорость чужого игрока':<38}{r['speed_smooth']:.0f} px/с "
          f"(в мире {TARGET_SPEED:.0f} px/с)")
    print(f"\nПодробности: {r['log']}")


def main():
    parser = argparse.ArgumentParser(description="Замер сети и плавности без запуска игры")
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--log", default="probe_loopback")
    args = parser.parse_args()
    report(run_probe(args.seconds, args.log))
    return 0


if __name__ == "__main__":
    sys.exit(main())

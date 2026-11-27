# language: Python, file: shared/world_waves.py
import math
import time
import random

W, H = 800, 600
SPEED = 5
SIZE = 32
BULLET_SPEED = 12
BULLET_LIFE = 2.0
SHOOT_COOLDOWN = 0.3
MAX_HP = 100
DAMAGE = 20
TURN_SPEED = 0.2

ENEMY_SPEED = 2
ENEMY_SIZE = 28
ENEMY_HP = 30
ENEMY_SHOOT_COOLDOWN = 2.0
ENEMY_BULLET_SPEED = 6
ENEMY_DAMAGE = 10
WAVE_COOLDOWN = 3.0

# усиления
UPGRADE_HP = "hp"
UPGRADE_DAMAGE = "damage"
UPGRADE_SPEED = "speed"
UPGRADE_COOLDOWN = "cooldown"

ALL_UPGRADES = [UPGRADE_HP, UPGRADE_DAMAGE, UPGRADE_SPEED, UPGRADE_COOLDOWN]


class WorldWaves:
    def __init__(self):
        self.players = {}
        self.bullets = []   # пули игроков
        self.enemy_bullets = []  # пули ботов
        self.enemies = []
        self.next_id = 1
        self.next_bullet_id = 1
        self.next_enemy_id = 1
        self.wave = 0
        self.wave_cooldown = WAVE_COOLDOWN
        self.game_over = False
        self.upgrades_offered = []  # 3 варианта
        self.upgrades_chosen = {}   # pid -> выбранное усиление
        self.waiting_upgrade = False
        # усиления на игрока
        self.player_upgrades = {}   # pid -> {"hp": 0, "damage": 0, "speed": 0, "cooldown": 0}

    def add_player(self, name: str = None) -> int:
        pid = self.next_id
        self.next_id += 1
        self.players[pid] = {
            "x": W // 2 + (pid - 1) * 60 - 60,
            "y": H // 2,
            "dx": 0, "dy": 0,
            "dir_x": 1, "dir_y": 0,
            "angle": 0, "target_angle": 0,
            "hp": MAX_HP, "alive": True,
            "respawn_at": 0.0,
            "last_shot": 0.0,
            "name": name or f"P{pid}",
        }
        self.player_upgrades[pid] = {"hp": 0, "damage": 0, "speed": 0, "cooldown": 0}
        return pid

    def remove_player(self, pid: int):
        self.players.pop(pid, None)
        self.player_upgrades.pop(pid, None)

    def reset(self):
        self.players.clear()
        self.bullets = []
        self.enemy_bullets = []
        self.enemies = []
        self.wave = 0
        self.wave_cooldown = WAVE_COOLDOWN
        self.game_over = False
        self.upgrades_offered = []
        self.upgrades_chosen = {}
        self.waiting_upgrade = False
        self.next_id = 1
        self.next_bullet_id = 1
        self.next_enemy_id = 1

    def set_input(self, pid: int, dx: int, dy: int):
        if pid not in self.players:
            return
        p = self.players[pid]
        if self.game_over or self.waiting_upgrade:
            p["dx"] = 0
            p["dy"] = 0
            return
        p["dx"] = max(-1, min(1, int(dx)))
        p["dy"] = max(-1, min(1, int(dy)))
        if dx != 0 or dy != 0:
            length = math.hypot(dx, dy)
            p["dir_x"] = dx / length
            p["dir_y"] = dy / length
            angle = -math.degrees(math.atan2(dy, dx))
            p["target_angle"] = angle

    def shoot(self, pid: int):
        if self.game_over or self.waiting_upgrade:
            return
        now = time.time()
        p = self.players.get(pid)
        if not p or not p["alive"]:
            return

        # усиление кулдауна
        up = self.player_upgrades.get(pid, {})
        cooldown = SHOOT_COOLDOWN * (0.85 ** up.get("cooldown", 0))

        if now - p["last_shot"] < cooldown:
            return
        p["last_shot"] = now
        bx = p["x"] + SIZE / 2
        by = p["y"] + SIZE / 2
        rad = math.radians(p["angle"])

        # усиление урона
        dmg = DAMAGE + 5 * up.get("damage", 0)

        self.bullets.append({
            "id": self.next_bullet_id,
            "owner": pid,
            "x": bx, "y": by,
            "vx": math.cos(rad) * BULLET_SPEED,
            "vy": -math.sin(rad) * BULLET_SPEED,
            "born": now,
            "damage": dmg,
        })
        self.next_bullet_id += 1

    def _spawn_wave(self):
        """Спавн волны ботов по краям экрана."""
        self.wave += 1
        count = 2 + self.wave * 2  # 4, 6, 8, 10...
        for i in range(count):
            side = random.choice(["top", "bottom", "left", "right"])
            if side == "top":
                ex, ey = random.randint(0, W - ENEMY_SIZE), -ENEMY_SIZE
            elif side == "bottom":
                ex, ey = random.randint(0, W - ENEMY_SIZE), H
            elif side == "left":
                ex, ey = -ENEMY_SIZE, random.randint(0, H - ENEMY_SIZE)
            else:
                ex, ey = W, random.randint(0, H - ENEMY_SIZE)

            self.enemies.append({
                "id": self.next_enemy_id,
                "x": ex, "y": ey,
                "hp": ENEMY_HP + self.wave * 5,
                "last_shot": 0.0,
                "angle": 0,
            })
            self.next_enemy_id += 1

    def _nearest_player(self, ex, ey):
        """Ближайший живой игрок."""
        best = None
        best_dist = float("inf")
        for pid, p in self.players.items():
            if not p["alive"]:
                continue
            d = math.hypot(p["x"] - ex, p["y"] - ey)
            if d < best_dist:
                best_dist = d
                best = p
        return best

    def tick(self):
        if self.game_over or self.waiting_upgrade:
            return

        now = time.time()

        # --- волна ---
        if not self.enemies:
            if self.wave_cooldown > 0:
                self.wave_cooldown -= 1 / 30
            else:
                self._spawn_wave()
                self.wave_cooldown = WAVE_COOLDOWN

        # --- игроки ---
        for pid, p in self.players.items():
            if not p["alive"]:
                continue

            # усиление скорости
            up = self.player_upgrades.get(pid, {})
            speed = SPEED + up.get("speed", 0)

            p["x"] = max(0, min(W - SIZE, p["x"] + p["dx"] * speed))
            p["y"] = max(0, min(H - SIZE, p["y"] + p["dy"] * speed))

            diff = p["target_angle"] - p["angle"]
            while diff > 180:
                diff -= 360
            while diff < -180:
                diff += 360
            p["angle"] += diff * TURN_SPEED

        # --- боты ---
        for e in self.enemies:
            target = self._nearest_player(e["x"], e["y"])
            if not target:
                continue
            dx = target["x"] - e["x"]
            dy = target["y"] - e["y"]
            dist = math.hypot(dx, dy)
            if dist > 1:
                e["x"] += (dx / dist) * ENEMY_SPEED
                e["y"] += (dy / dist) * ENEMY_SPEED
                e["angle"] = -math.degrees(math.atan2(dy, dx))

            # стрельба ботов
            if now - e["last_shot"] > ENEMY_SHOOT_COOLDOWN:
                e["last_shot"] = now
                rad = math.radians(e["angle"])
                self.enemy_bullets.append({
                    "x": e["x"] + ENEMY_SIZE / 2,
                    "y": e["y"] + ENEMY_SIZE / 2,
                    "vx": math.cos(rad) * ENEMY_BULLET_SPEED,
                    "vy": -math.sin(rad) * ENEMY_BULLET_SPEED,
                    "born": now,
                })

        # --- пули игроков ---
        alive_bullets = []
        for b in self.bullets:
            if now - b["born"] > BULLET_LIFE:
                continue
            b["x"] += b["vx"]
            b["y"] += b["vy"]
            if b["x"] < -20 or b["x"] > W + 20 or b["y"] < -20 or b["y"] > H + 20:
                continue

            hit = False
            for e in self.enemies:
                if (e["x"] <= b["x"] <= e["x"] + ENEMY_SIZE and
                        e["y"] <= b["y"] <= e["y"] + ENEMY_SIZE):
                    e["hp"] -= b["damage"]
                    hit = True
                    break
            if not hit:
                alive_bullets.append(b)
        self.bullets = alive_bullets

        # убрать мёртвых ботов
        self.enemies = [e for e in self.enemies if e["hp"] > 0]

        # --- пули ботов ---
        alive_enemy_bullets = []
        for b in self.enemy_bullets:
            if now - b["born"] > BULLET_LIFE:
                continue
            b["x"] += b["vx"]
            b["y"] += b["vy"]
            if b["x"] < -20 or b["x"] > W + 20 or b["y"] < -20 or b["y"] > H + 20:
                continue
            hit = False
            for pid, p in self.players.items():
                if not p["alive"]:
                    continue
                if (p["x"] <= b["x"] <= p["x"] + SIZE and
                        p["y"] <= b["y"] <= p["y"] + SIZE):
                    p["hp"] -= ENEMY_DAMAGE
                    hit = True
                    if p["hp"] <= 0:
                        p["hp"] = 0
                        p["alive"] = False
                    break
            if not hit:
                alive_enemy_bullets.append(b)
        self.enemy_bullets = alive_enemy_bullets

        # --- проверка game over ---
        if not any(p["alive"] for p in self.players.values()):
            self.game_over = True

        # --- проверка конца волны ---
        if not self.enemies and self.wave > 0:
            self.waiting_upgrade = True
            self.upgrades_offered = random.sample(ALL_UPGRADES, 3)
            self.upgrades_chosen = {}

    def choose_upgrade(self, pid: int, upgrade: str):
        if upgrade not in self.upgrades_offered:
            return
        self.upgrades_chosen[pid] = upgrade
        if pid in self.player_upgrades:
            self.player_upgrades[pid][upgrade] += 1

        # все живые выбрали?
        alive_ids = [p for p, pl in self.players.items() if pl["alive"]]
        if all(p in self.upgrades_chosen for p in alive_ids):
            # респавн всех + применить бонусы
            for p_id, p_data in self.players.items():
                p_data["alive"] = True
                up = self.player_upgrades.get(p_id, {})
                p_data["hp"] = MAX_HP + 30 * up.get("hp", 0)
            self.waiting_upgrade = False
            self.upgrades_offered = []
            self.upgrades_chosen = {}

    def snapshot(self) -> dict:
        return {
            "players": {
                str(pid): {
                    "x": p["x"], "y": p["y"], "name": p["name"],
                    "hp": p["hp"], "alive": p["alive"],
                    "angle": p["angle"],
                }
                for pid, p in self.players.items()
            },
            "bullets": [{"x": b["x"], "y": b["y"]} for b in self.bullets],
            "enemies": [
                {"x": e["x"], "y": e["y"], "hp": e["hp"], "angle": e["angle"]}
                for e in self.enemies
            ],
            "enemy_bullets": [
                {"x": b["x"], "y": b["y"]} for b in self.enemy_bullets
            ],
            "wave": self.wave,
            "game_over": self.game_over,
            "waiting_upgrade": self.waiting_upgrade,
            "upgrades_offered": self.upgrades_offered,
        }
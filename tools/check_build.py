# language: Python, file: tools/check_build.py
"""Проверка собранного .exe без его запуска.

Запускать собранную игру «вслепую» смысла нет: окно никто не увидит, а ошибку в
сборке это всё равно не покажет. Надёжнее разобрать архив PyInstaller и ответить
на три вопроса:

  1. попали ли в файл нужные модули (игра и shared/);
  2. не потащили ли мы лишнее — Kivy, tkinter и numpy раздувают файл в разы;
  3. какое у файла приложение: с окном или с консолью.

Запуск:  python tools/check_build.py ["dist/DOTA Mini Arena.exe"]
"""
import os
import struct
import sys

MAX_SIZE_MB = 60

# Что обязано быть внутри: игра, общие модули, pygame и стандартная библиотека,
# на которой держится сетевой слой.
REQUIRED_MODULES = (
    "main_pygame",
    "shared",
    "shared.world",
    "shared.session",
    "shared.sync",
    "shared.protocol",
    "pygame",
    "pygame.sprite",
    "socket",
    "threading",
    "json",
)

CRITICAL_MODULES = REQUIRED_MODULES

# Имена библиотек ищутся по подстроке: у них в названии версия и разрядность
REQUIRED_NATIVE = ("python3", "SDL2.dll", "SDL2_ttf", "_freetype")

# Если что-то из этого попало внутрь, сборка случайно затянула другую ветку
UNWANTED = ("kivy", "tkinter", "numpy", "pandas", "matplotlib")


def find_exe(argv):
    if len(argv) > 1:
        return argv[1]
    for root, _dirs, files in os.walk("dist"):
        for name in files:
            if name.lower().endswith(".exe"):
                return os.path.join(root, name)
    return None


def archive_contents(path):
    """Список всего, что лежит внутри one-file сборка (модули и библиотеки)."""
    try:
        from PyInstaller.archive.readers import pkg_archive_contents
        return list(pkg_archive_contents(path, recursive=True))
    except ImportError:                              # PyInstaller < 6
        from PyInstaller.archive.readers import CArchiveReader
        return list(CArchiveReader(path).toc)


def has_module(names, name):
    return any(n == name or n.startswith(name + ".") for n in names)


def windows_subsystem(path):
    """2 = GUI (окно без консоли), 3 = консоль.

    Ищем поле Subsystem в заголовке PE: 4 байта подписи "PE", 20 байт
    COFF-заголовка, и внутри необязательного заголовка смещение 68.
    """
    with open(path, "rb") as fh:
        fh.seek(0x3C)
        pe_offset = struct.unpack("<I", fh.read(4))[0]
        fh.seek(pe_offset + 4 + 20 + 68)
        return struct.unpack("<H", fh.read(2))[0]


def main(argv):
    exe = find_exe(argv)
    if not exe or not os.path.exists(exe):
        print("Собранный файл не найден. Сначала соберите его: build_exe.ps1")
        return 2

    size_mb = os.path.getsize(exe) / 1024 / 1024
    print(f"Проверяю {exe} ({size_mb:.1f} МБ)")
    names = archive_contents(exe)
    print(f"  записей внутри: {len(names)}, "
          f"DLL/PYD: {len([n for n in names if n.lower().endswith(('.dll', '.pyd'))])}")

    problems = []

    missing = [m for m in CRITICAL_MODULES if not has_module(names, m)]
    if missing:
        problems.append("не найдены модули: " + ", ".join(missing))
    else:
        print(f"  модули игры на месте; pygame: "
              f"{len([n for n in names if n.startswith('pygame')])} записей")

    absent_native = [lib for lib in REQUIRED_NATIVE if not any(lib in n for n in names)]
    if absent_native:
        problems.append("не найдены библиотеки: " + ", ".join(absent_native))
    else:
        print("  Python, SDL2 и C-модули pygame внутри файла")

    extras = [name for name in UNWANTED if has_module(names, name)]
    if extras:
        problems.append("в файл попало лишнее: " + ", ".join(extras))
    else:
        print("  лишнего нет: Kivy, tkinter и numpy не потянули")

    subsystem = windows_subsystem(exe)
    labels = {2: "приложение с окном (консоль не открывается)", 3: "консольное приложение"}
    print(f"  режим запуска: {labels.get(subsystem, subsystem)}")
    if subsystem != 2:
        problems.append("ожидалось приложение с окном: соберите с --windowed")

    if size_mb > MAX_SIZE_MB:
        problems.append(f"файл получился {size_mb:.0f} МБ — похоже, попало лишнее")

    if problems:
        print("\nСБОРКА НЕ ГОТОВА:")
        for problem in problems:
            print("  -", problem)
        return 1
    print("\nСборка проверена: файл можно нести на защиту.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

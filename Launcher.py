"""LunLauncher — Minecraft-лаунчер (PyQt6).
Установка: pip install PyQt6 minecraft-launcher-lib pypresence
Запуск:    python lunlauncher.py
"""
import sys, os, json, socket, shutil, random, subprocess, threading, hashlib, uuid, webbrowser, traceback, time, struct, ssl
import logging, logging.handlers
import re, math, datetime, urllib.request, urllib.error, urllib.parse, zipfile
from pathlib import Path
from PyQt6.QtCore import Qt, QTimer, QPropertyAnimation, QPointF, pyqtSignal, QEvent
from PyQt6.QtGui import QIcon, QColor, QPainter, QPainterPath, QLinearGradient, QBrush, QPen
from PyQt6.QtWidgets import (QApplication, QWidget, QFrame, QLabel, QPushButton, QLineEdit, QSlider,
    QComboBox, QCheckBox, QVBoxLayout, QHBoxLayout, QGridLayout, QStackedWidget, QButtonGroup,
    QProgressBar, QFileDialog, QGraphicsDropShadowEffect, QDialog, QMessageBox, QScrollArea, QPlainTextEdit)

try:
    from pypresence import Presence
except ImportError:
    Presence = None

VERSION = "1.5.4.1"
DISCORD_URL = "https://discord.gg/EG9yhuX5BU"
SITE_URL = "https://lunlauncher.netlify.app"
# Файл с последней версией на сайте. Формат: {"version": "1.5.3.1", "download": "https://.../LunLauncher.exe",
#   "download_py": "https://.../launcher.py", "notes": "что нового"}
UPDATE_JSON_URL = SITE_URL + "/version.json"


LOG_DIR = Path.home() / ".lunlauncher" / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
logger = logging.getLogger("LunLauncher")
logger.setLevel(logging.INFO)
_handler = logging.handlers.RotatingFileHandler(LOG_DIR / "launcher.log", maxBytes=5*1024*1024, backupCount=4, encoding="utf-8")
_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(_handler)
def redact(text):
    return re.sub(r'(?i)((?:accessToken|clientToken|password|authorization|token|rlkey|session)\s*[=: ]\s*)[^\s&,;]+', r'\1[hidden]', str(text))
def record_error(text):
    logger.error(redact(text))
def exception_hook(t, v, tb):
    record_error(''.join(traceback.format_exception(t,v,tb)))
    sys.__excepthook__(t,v,tb)
sys.excepthook = exception_hook
threading.excepthook = lambda a: exception_hook(a.exc_type,a.exc_value,a.exc_traceback)

def version_meta(root, version):
    return json.loads((Path(root)/"versions"/version/(version+".json")).read_text(encoding="utf-8"))

def resolve_java(mll, root, version, cb, choice="Автоматически"):
    meta = version_meta(root, version)
    j = meta.get("javaVersion", {})
    major = j.get("majorVersion", 8)
    component = j.get("component", "jre-legacy")
    def valid(path):
        if not path or not Path(path).is_file(): return False
        try:
            r = subprocess.run([str(path), "-version"], capture_output=True, text=True, timeout=15, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            m = re.search(r'version "(?:1\.)?(\d+)', r.stderr+r.stdout)
            return r.returncode == 0 and m and int(m.group(1)) == major
        except (OSError, subprocess.SubprocessError): return False
    if choice == "Системная Java":
        path = shutil.which("java")
        if not valid(path): raise RuntimeError(f"Системная Java {major} не найдена или несовместима")
        return str(Path(path).resolve())
    cb["setStatus"](f"Проверка Java {major} ({component})")
    path = mll.runtime.get_executable_path(component, root)
    if not valid(path):
        cb["setStatus"](f"Установка Java {major}")
        mll.runtime.install_jvm_runtime(component, root, callback=cb)
        path = mll.runtime.get_executable_path(component, root)
    if not valid(path): raise RuntimeError(f"Java {major}: исполняемый файл отсутствует или несовместим: {path}")
    return str(Path(path).resolve())

def fix_inherited_jar(cmd, root, target):
    meta = version_meta(root,target)
    if not meta.get("inheritsFrom"): return cmd
    root = Path(root).resolve()
    missing = root / "versions" / target / (target+".jar")
    if missing.exists() or meta.get("downloads",{}).get("client"): return cmd
    parent = meta.get("jar") or meta["inheritsFrom"]
    seen = {target}
    while parent not in seen:
        seen.add(parent)
        pm = version_meta(root,parent)
        jar = root / "versions" / parent / (parent+".jar")
        if jar.is_file():
            return [os.pathsep.join(str(jar) if Path(x).resolve()==missing else x for x in a.split(os.pathsep)) if i and cmd[i-1] in ("-cp","-classpath","--class-path") else a for i,a in enumerate(cmd)]
        parent = pm.get("jar") or pm.get("inheritsFrom")
        if not parent: break
    return cmd

class DownloadError(RuntimeError):
    pass


def forge_mirrors(url):
    u = urllib.parse.urlsplit(url)
    if u.scheme == "https" and u.hostname == "maven.minecraftforge.net":
        return ["https://files.minecraftforge.net/maven" + u.path,
                "https://bmclapi2.bangbang93.com/maven" + u.path]
    return []


def install_network_policy(game_dir, status):
    # minecraft-launcher-lib uses requests; limit policy to this worker thread.
    import requests
    original = requests.sessions.Session.request
    owner = threading.get_ident()
    hashes = {}
    for meta in (Path(game_dir) / "versions").glob("*/*.json"):
        try:
            for lib in json.loads(meta.read_text(encoding="utf-8")).get("libraries", []):
                a = lib.get("downloads", {}).get("artifact", {})
                if a.get("url") and a.get("sha1"):
                    hashes[a["url"]] = a["sha1"]
        except (OSError, ValueError, TypeError):
            pass

    def request(session, method, url, **kwargs):
        if threading.get_ident() != owner or method.upper() != "GET" or not isinstance(url, str):
            return original(session, method, url, **kwargs)
        kwargs["timeout"] = (20, 90)
        kwargs["verify"] = True
        errors = []
        for candidate in [url] + forge_mirrors(url):
            expected = hashes.get(url)
            if candidate != url and not expected:
                # Never trust a checksum supplied by the same untrusted mirror.
                try:
                    with original(session, "GET", url + ".sha1", timeout=(10, 20), verify=True) as r:
                        r.raise_for_status()
                        match = re.match(r"^([a-fA-F0-9]{40})(?:\s|$)", r.text.strip())
                        expected = match.group(1) if match else None
                except requests.RequestException as e:
                    errors.append(f"SHA-1 {url}: {e}")
                if not expected:
                    errors.append(f"{candidate}: нет доверенной SHA-1, зеркало пропущено")
                    continue
            for attempt in range(3):
                try:
                    status(f"Скачивание: {urllib.parse.urlsplit(candidate).hostname} ({attempt+1}/3)")
                    response = original(session, method, candidate, **kwargs)
                    try:
                        response.raise_for_status()
                        if candidate != url and hashlib.sha1(response.content).hexdigest().lower() != expected.lower():
                            raise DownloadError("SHA-1 не совпадает")
                        return response
                    except Exception:
                        response.close()
                        raise
                except (requests.RequestException, DownloadError) as e:
                    errors.append(f"{candidate} [{attempt+1}/3]: {type(e).__name__}: {e}")
                    if attempt < 2: time.sleep(2 ** attempt)
        raise DownloadError("\n".join(errors))
    requests.sessions.Session.request = request
    return lambda: setattr(requests.sessions.Session, "request", original)


def repair_libraries(game_dir, target, status):
    root = Path(game_dir).resolve()
    libroot = root / "libraries"
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    seen = set()
    while target:
        if target in seen:
            raise RuntimeError("Циклическое наследование версии")
        seen.add(target)
        meta = json.loads((root / "versions" / target / (target + ".json")).read_text(encoding="utf-8"))
        for lib in meta.get("libraries", []):
            rules = lib.get("rules", [])
            if rules:
                allowed = False
                platform = {"win32":"windows", "darwin":"osx"}.get(sys.platform, "linux")
                for rule in rules:
                    if rule.get("features") or rule.get("os", {}).get("name", platform) != platform:
                        continue
                    allowed = rule.get("action") == "allow"
                if not allowed:
                    continue
            artifact = lib.get("downloads", {}).get("artifact")
            if not artifact:
                continue
            rel = artifact.get("path")
            if not rel:
                continue
            path = (libroot / rel).resolve()
            if not path.is_relative_to(libroot.resolve()):
                raise RuntimeError("Недопустимый путь библиотеки")
            def valid(p):
                if not p.is_file(): return False
                if artifact.get("size") is not None and p.stat().st_size != artifact["size"]: return False
                if artifact.get("sha1"):
                    h = hashlib.sha1()
                    with p.open("rb") as f:
                        for chunk in iter(lambda: f.read(1024*1024), b""): h.update(chunk)
                    return h.hexdigest().lower() == artifact["sha1"].lower()
                return zipfile.is_zipfile(p) if path.suffix == ".jar" else True
            if valid(path): continue
            url = artifact.get("url", "")
            if not url.startswith("https://"):
                raise RuntimeError(f"Требуется переустановка ядра: {rel}")
            status(f"Восстановление библиотеки: {path.name}")
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".part")
            errors = []
            success = False
            for candidate in [url] + (forge_mirrors(url) if artifact.get("sha1") else []):
                for attempt in range(3):
                    try:
                        status(f"Библиотека: {path.name} · {urllib.parse.urlsplit(candidate).hostname}")
                        with opener.open(candidate, timeout=90) as src, tmp.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        if not valid(tmp): raise DownloadError(f"Неверная контрольная сумма: {rel}")
                        os.replace(tmp, path)
                        success = True
                        break
                    except Exception as e:
                        errors.append(f"{candidate} [{attempt+1}/3]: {type(e).__name__}: {e}")
                        if attempt < 2: time.sleep(2 ** attempt)
                    finally:
                        tmp.unlink(missing_ok=True)
                if success: break
            if not success: raise DownloadError("\n".join(errors))
        target = meta.get("inheritsFrom")


def forge_generated_paths(root, version, loader_version):
    # Known Forge 1.20.1 processor outputs; other versions retain normal checks.
    if version != "1.20.1" or str(loader_version) != "47.4.10":
        return []
    base = Path(root) / "libraries"
    mcp = "1.20.1-20230612.114412"
    forge = "1.20.1-47.4.10"
    return [base / "net" / "minecraft" / "client" / mcp / ("client-" + mcp + "-" + kind + ".jar")
            for kind in ("srg", "extra")] + [base / "net" / "minecraftforge" / "forge" / forge / ("forge-" + forge + "-client.jar")]


def invalid_forge_outputs(root, version, loader_version):
    invalid = []
    for path in forge_generated_paths(root, version, loader_version):
        try:
            with zipfile.ZipFile(path) as jar:
                if not jar.namelist() or jar.testzip() is not None:
                    invalid.append(path)
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
            invalid.append(path)
    return invalid


def ensure_forge_outputs(mll, mod_loader, root, version, loader_version, target, java, cb):
    invalid = invalid_forge_outputs(root, version, loader_version)
    if not invalid:
        return target
    cb["setStatus"]("Восстановление файлов Forge: SRG, Extra, Client")
    logger.warning("Forge processor outputs missing or invalid: %s", invalid)
    if not Path(java).is_file():
        raise RuntimeError(f"Java для установки Forge не найдена: {java}")
    # Remove only invalid generated artifacts so processors cannot reuse them.
    for path in invalid:
        path.unlink(missing_ok=True)
    mll.install.install_minecraft_version(version, root, callback=cb)
    target = mod_loader.install(version, root, loader_version=loader_version, callback=cb, java=java)
    remaining = invalid_forge_outputs(root, version, loader_version)
    if remaining:
        raise RuntimeError("Forge не создал необходимые JAR после восстановления:\n" + "\n".join(map(str, remaining)))
    cb["setStatus"]("Файлы Forge восстановлены")
    return target


def validate_launch_paths(cmd):
    if not cmd or not Path(cmd[0]).is_file():
        raise RuntimeError(f"Java не найдена: {cmd[0] if cmd else 'пустая команда'}")
    for i, arg in enumerate(cmd[:-1]):
        if arg not in ("-p", "--module-path", "-cp", "-classpath", "--class-path"):
            continue
        value = cmd[i+1]
        if "${" in value:
            raise RuntimeError("Не разрешена переменная пути Java: " + value)
        for item in value.split(os.pathsep):
            if item and not Path(item).exists():
                raise RuntimeError("Отсутствует библиотека Java: " + item)


def explain_exit(rc, log):
    log = log.lower()
    if "invalid paths argument" in log and "contained no existing paths" in log:
        return "Forge не видит файлы клиента (SRG/Extra/Client). Проверьте установку и пути к библиотекам."
    if "bootstraplauncher" in log or "securejarhandler" in log or "modulenotfoundexception" in log or "findexception" in log:
        return "Ошибка загрузки Forge: отсутствует библиотека или неверен ModulePath/ClassPath."
    if "unsupportedclassversionerror" in log: return "Несовместимая версия Java."
    if "outofmemoryerror" in log: return "Недостаточно памяти Java."
    if "classnotfoundexception" in log or "noclassdeffounderror" in log: return "Не найден класс Java: проверьте библиотеки и зависимости модов."
    if "glfw error" in log: return "Ошибка инициализации графики GLFW."
    return EXIT_CODES.get(rc, "Причина не определена; см. журнал запуска.")

def resource_path(name: str) -> Path:
    """Путь к ресурсу и в обычном запуске, и внутри .exe (PyInstaller)."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / name
CFG = Path.home() / ".lunlauncher" / "config.json"

# ВСТАВЬ СЮДА СВОЙ CLIENT ID ИЗ DISCORD DEVELOPER PORTAL
DISCORD_CLIENT_ID = "1568672981872287876" 

# Словарь с кодами ошибок
EXIT_CODES = {
    1: "Ошибка 1: Причина определяется по журналу запуска.",
    -1073741819: "Ошибка -1073741819 (Access Violation): Устаревшие драйвера, конфликт с D3DGear или другой программой записи экрана, либо нехватка ОЗУ.",
    -1073740777: "Ошибка -1073740777: Часто возникает из-за программы D3DGear. Удалите её, если она установлена.",
    -805306369: "Ошибка -805306369: Заканчивается оперативная память. Закройте фоновые приложения или выделите больше ОЗУ в настройках лаунчера.",
    134: "Ошибка 134: Проблема с Java. Проверьте, установлена ли Java 17 (для 1.20.1).",
    -2147483645: "Ошибка -2147483645: Повреждение реестра или прерванная установка Java. Переустановите Java.",
    139: "Ошибка 139 (Segmentation fault): Проблема с драйверами или операционной системой.",
    225: "Ошибка 225: Ошибка в настройках. Попробуйте нажать '🧹 Сбросить моды'."
}

# Настройка обхода блокировок (использование системного VPN/Proxy и игнорирование MITM)
_ssl_ctx = ssl.create_default_context()

urllib.request.install_opener(urllib.request.build_opener(
    urllib.request.ProxyHandler(), 
    urllib.request.HTTPSHandler(context=_ssl_ctx)
))

# Первая сборка — LunCraft Beta с авто-установкой модов + авто-сервер
DEFAULT_BUILDS = [
    {"name": "LunCraft Beta", "instance_name": "LunCraftBeta", "version": "1.20.1", "loader": "forge", "loader_version": "47.4.10",
     "colors": ["#FBBF24", "#9F1239"], "auto_mods": True,
     "auto_server": {"name": "LunCraftBeta", "ip": "mc.kineticcraft.ru:25574"},
     "mods_url": "https://www.dropbox.com/scl/fo/mzg7ktwbmiaaj5nxxyp6i/ALA7LGfHUuyHElep65EbSOo?rlkey=4fd7gni12swcojo554n6pjice&st=pyfr5e5q&dl=1"},
    {"name": "Vanilla 1.20.1", "version": "1.20.1", "loader": "vanilla", "colors": ["#E11D48", "#14532D"]},
    {"name": "Lunar Tech", "version": "1.20.1", "loader": "forge", "colors": ["#FBBF24", "#9F1239"]},
    {"name": "Night Survival", "version": "1.19.4", "loader": "fabric", "colors": ["#9F1239", "#064E3B"]},
    {"name": "Skyblock", "version": "1.20.4", "loader": "vanilla", "colors": ["#FDE68A", "#16A34A"]},
    {"name": "PvP Arena", "version": "1.8.9", "loader": "vanilla", "colors": ["#16A34A", "#7F1D1D"]},
    {"name": "Magic Realm", "version": "1.18.2", "loader": "forge", "colors": ["#F59E0B", "#166534"]},
    {"name": "KineticCraft 20(old)", "instance_name": "KineticCraft20", "version": "1.20.1", "loader": "forge", "loader_version": "47.4.10", "colors": ["#FBBF24", "#9F1239"]},
]

VERSIONS = ["26.4", "26.3", "26.2", "26.1.2", "26.1.1", "26.1", "1.21.11", "1.21.10", "1.21.9", "1.21.8", "1.21.7", "1.21.6", "1.21.5", "1.21.4", "1.21.1", "1.20.6", "1.20.4", "1.20.1", "1.20",
            "1.19.4", "1.19.2", "1.19", "1.18.2", "1.17.1", "1.16.5",
            "1.15.2", "1.14.4", "1.12.2", "1.8.9"]
def fetch_game_versions():
    with urllib.request.urlopen("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json", timeout=12) as r:
        data = json.load(r)
    return [v["id"] for v in data["versions"] if v["type"] == "release" and re.fullmatch(r"\d+(?:\.\d+)+", v["id"]) and tuple(map(int, v["id"].split("."))) <= (26, 4, 999)]

COLORS = [("#E11D48","#14532D"), ("#FBBF24","#9F1239"), ("#FDE68A","#16A34A"),
          ("#EC4899","#831843"), ("#F59E0B","#78350F"), ("#10B981","#064E3B"),
          ("#3B82F6","#1E3A8A"), ("#EF4444","#7F1D1D")]

QSS = """
* { font-family: 'Montserrat','Inter','Segoe UI',sans-serif; color:#fff; font-size:13px; }
QLabel { background:transparent; }
#root { background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #0D2418,stop:1 #08140E); border:1px solid rgba(251,191,36,115); border-radius:16px; }
#top { background:#10261B; border-top-left-radius:16px; border-top-right-radius:16px; border-bottom:1px solid rgba(251,191,36,71); }
#side { background:#0E2F20; border-left:1px solid rgba(251,191,36,71); }
#foot { background:#10261B; border-bottom-left-radius:16px; border-bottom-right-radius:16px; border-top:1px solid rgba(251,191,36,71); }
#foot QLabel { color:#FDE68A; font-size:12px; }
#glass { background:#10261B; border:1px solid rgba(251,191,36,71); border-radius:16px; }
#h2 { font-size:22px; font-weight:700; } #sub { color:#FDE68A; }
#avatar { background:#1F4A32; border:2px solid #E11D48; border-radius:32px; }
#nickL { font-size:20px; font-weight:700; } #ok { color:#FDE68A; } #err { color:#FDA4AF; font-size:12px; }
#val { font-size:22px; font-weight:800; color:#FEF3C7; } #lab { color:#FDE68A; font-weight:600; }
QLineEdit, QComboBox { background:#0A1A12; border:1px solid rgba(251,191,36,89); border-radius:12px; padding:12px 14px; font-size:14px; selection-background-color:#E11D48; }
QLineEdit:focus, QComboBox:focus { border:1px solid #FBBF24; }
QComboBox::drop-down { border:0; width:26px; }
QComboBox QAbstractItemView { background:#10261B; border:1px solid #E11D48; selection-background-color:#9F1239; }
QPushButton[cls="primary"] { background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #E11D48,stop:1 #9F1239); border-radius:12px; padding:12px 26px; font-weight:700; }
QPushButton[cls="primary"]:disabled { background:#3b2a5c; color:#9d8ec4; }
QPushButton[cls="ghost"] { background:rgba(251,191,36,38); border:1px solid rgba(251,191,36,89); border-radius:12px; padding:10px 18px; color:#FEF3C7; font-weight:600; }
QPushButton[cls="ghost"]:hover { background:rgba(251,191,36,77); }
QPushButton[cls="big"] { background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #E11D48,stop:1 #9F1239); border-radius:16px; padding:22px 10px; font-size:17px; font-weight:800; }
QPushButton[cls="big"]:disabled { background:#3b2a5c; color:#9d8ec4; }
QPushButton[cls="win"] { background:transparent; border-radius:8px; padding:4px 10px; color:#FDE68A; font-size:14px; }
QPushButton[cls="win"]:hover { background:#E11D48; color:#fff; }
QPushButton[cls="tab"] { text-align:left; background:transparent; border:0; border-left:4px solid transparent; border-radius:10px; padding:13px 14px; color:#FDE68A; font-weight:600; font-size:14px; }
QPushButton[cls="tab"]:hover { background:rgba(251,191,36,31); color:#fff; }
QPushButton[cls="tab"]:checked { color:#fff; border-left:4px solid #FBBF24; background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 rgba(251,191,36,82),stop:1 rgba(0,0,0,0)); }
#card { background:#10261B; border:1px solid rgba(251,191,36,71); border-radius:14px; }
#card:hover { border:1px solid #E11D48; }
#card[sel="true"] { border:2px solid #FBBF24; }
#card QPushButton { background:rgba(251,191,36,41); border:1px solid rgba(251,191,36,89); border-radius:10px; padding:7px; color:#FEF3C7; font-weight:600; font-size:12px; }
#card[sel="true"] QPushButton { background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #E11D48,stop:1 #9F1239); color:#fff; border:0; }
QSlider::groove:horizontal { height:8px; border-radius:4px; background:rgba(251,191,36,51); }
QSlider::sub-page:horizontal { border-radius:4px; background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #9F1239,stop:1 #FBBF24); }
QSlider::handle:horizontal { width:20px; height:20px; margin:-7px 0; border-radius:10px; background:#fff; border:4px solid #FBBF24; }
QCheckBox { spacing:10px; font-size:14px; }
QCheckBox::indicator { width:20px; height:20px; border-radius:7px; border:1px solid #E11D48; background:#0A1A12; }
QCheckBox::indicator:checked { background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #FBBF24,stop:1 #9F1239); }
QProgressBar { background:rgba(251,191,36,46); border:0; border-radius:3px; max-height:6px; }
QProgressBar::chunk { background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #E11D48,stop:1 #FBBF24); border-radius:3px; }
QScrollArea { background:transparent; border:0; }

/* Полоса прокрутки: широкая, за неё удобно хвататься мышью */
QScrollBar:vertical { background:rgba(251,191,36,28); width:16px; margin:0; border-radius:8px; }
QScrollBar::handle:vertical { background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #E11D48,stop:1 #FBBF24); min-height:60px; border-radius:8px; margin:2px; }
QScrollBar::handle:vertical:hover { background:#FDE68A; }
QScrollBar::handle:vertical:pressed { background:#D8B4FE; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; width:0; background:none; border:0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }
QScrollBar:horizontal { background:rgba(251,191,36,28); height:16px; margin:0; border-radius:8px; }
QScrollBar::handle:horizontal { background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #E11D48,stop:1 #FBBF24); min-width:60px; border-radius:8px; margin:2px; }
QScrollBar::handle:horizontal:hover { background:#FDE68A; }
QScrollBar::handle:horizontal:pressed { background:#D8B4FE; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { height:0; width:0; background:none; border:0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background:transparent; }

/* Стилизация окна ошибки и контекстных меню */
/* ===== Интерфейс в стиле классического лаунчера ===== */
#bar { background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #22A04A,stop:1 #15803D); border-top:1px solid rgba(251,191,36,140); }
#bar QLabel { color:#ECFDF5; font-size:11px; font-weight:600; }
#bar QComboBox { background:#F0FDF4; color:#10261B; border:1px solid #0B5D2A; border-radius:4px; padding:6px 10px; font-weight:600; }
#bar QComboBox:disabled { background:#BBD9C4; color:#4B6355; }
#bar QComboBox QAbstractItemView { background:#F0FDF4; color:#10261B; border:1px solid #0B5D2A; selection-background-color:#16A34A; selection-color:#fff; }
QPushButton[cls="play"] { background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #FDE68A,stop:1 #F59E0B); color:#3B2400; border:1px solid #B45309; border-radius:6px; padding:12px 10px; font-size:18px; font-weight:800; }
QPushButton[cls="play"]:hover { background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #FEF3C7,stop:1 #FBBF24); }
QPushButton[cls="play"]:disabled { background:#A8A29E; color:#44403C; border:1px solid #78716C; }
QPushButton[cls="ico"] { background:transparent; border:0; border-radius:8px; color:#fff; font-size:24px; }
QPushButton[cls="ico"]:hover { background:rgba(255,255,255,45); }
QPushButton[cls="side"] { text-align:left; background:rgba(255,255,255,20); border:0; border-radius:6px; padding:8px 12px; color:#FEF3C7; font-size:12px; font-weight:800; letter-spacing:1px; }
QPushButton[cls="side"]:hover { background:rgba(251,191,36,70); }
QPushButton[cls="side"]:checked { background:#E11D48; color:#fff; }
QPushButton[cls="side2"] { text-align:left; background:transparent; border:1px solid rgba(251,191,36,110); border-radius:6px; padding:6px 12px; color:#FDE68A; font-size:11px; font-weight:700; }
QPushButton[cls="side2"]:hover { background:rgba(251,191,36,60); color:#fff; }
QPushButton[cls="discord"] { text-align:left; background:#5865F2; border:0; border-radius:6px; padding:8px 12px; color:#fff; font-size:12px; font-weight:800; letter-spacing:1px; }
QPushButton[cls="discord"]:hover { background:#7983F5; }
QPushButton[cls="site"] { text-align:left; background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #FDE68A,stop:1 #F59E0B); border:0; border-radius:6px; padding:8px 12px; color:#3B2400; font-size:12px; font-weight:800; letter-spacing:1px; }
QPushButton[cls="site"]:hover { background:qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #FEF3C7,stop:1 #FBBF24); }
QPushButton[cls="ip"] { background:#E11D48; color:#fff; border:0; border-radius:4px; padding:6px 16px; font-weight:700; }
QPushButton[cls="ip"]:hover { background:#F43F5E; }
#srvhead { background:#E11D48; color:#fff; font-size:16px; font-weight:800; padding:9px 16px; border-top-left-radius:8px; border-top-right-radius:8px; }
#srvrow { background:#FEF3C7; }
#news { background:#FEF9E7; border-radius:8px; border:1px solid rgba(251,191,36,140); }

QMessageBox, QDialog { background-color: #10261B; border: 1px solid #E11D48; border-radius: 12px; }
QMessageBox QLabel { color: #fff; font-size: 14px; }
QMessageBox QPushButton { background-color: #E11D48; color: #fff; border: 1px solid #FBBF24; border-radius: 6px; padding: 6px 16px; min-width: 70px; font-weight: bold; }
QMessageBox QPushButton:hover { background-color: #FBBF24; }
QTextEdit, QTextBrowser { background-color: #0A1A12; color: #FFFFFF; border: 1px solid #E11D48; }

QMenu { background-color: #10261B; border: 1px solid #E11D48; border-radius: 6px; color: #fff; }
QMenu::item { padding: 6px 24px; background: transparent; }
QMenu::item:selected { background-color: #E11D48; color: #fff; }
QMenu::separator { height: 1px; background: #E11D48; margin: 4px 10px; }
"""

# --- Класс для работы с Discord Rich Presence ---
class DiscordRPC(threading.Thread):
    def __init__(self, client_id):
        super().__init__(daemon=True)
        self.client_id = client_id
        self.rpc = None
        self.connected = False
        self.start_time = int(time.time())
        self.start()

    def run(self):
        if not Presence or self.client_id == "123456789012345678":
            return
        try:
            self.rpc = Presence(self.client_id)
            self.rpc.connect()
            self.connected = True
            self.update_state("В лаунчере", "Выбирает сборку")
        except Exception as e:
            print("Discord RPC Error:", e)

    def update_state(self, details, state):
        if self.connected and self.rpc:
            try:
                self.rpc.update(
                    details=details,
                    state=state,
                    large_image="logo",
                    large_text="LunLauncher",
                    start=self.start_time
                )
            except Exception:
                pass

def glow(w, r=0):
    e = QGraphicsDropShadowEffect(w); e.setOffset(0, 0); e.setBlurRadius(r)
    e.setColor(QColor(251, 191, 36, 190)); w.setGraphicsEffect(e); return e

def total_ram_mb():
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**20
    except (ValueError, OSError, AttributeError):
        try:
            import ctypes
            class M(ctypes.Structure):
                _fields_ = [("l", ctypes.c_ulong), ("m", ctypes.c_ulong)] + \
                           [(n, ctypes.c_ulonglong) for n in ("tp","ap","tpf","apf","tv","av","ae")]
            m = M(); m.l = ctypes.sizeof(M)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return 8192
            return m.tp // 2**20
        except Exception:
            return 8192

def online(timeout=1.5):
    for host in ("1.1.1.1", "8.8.8.8", "77.88.8.8"): 
        try:
            socket.create_connection((host, 53), timeout).close()
            return True
        except OSError:
            pass
    return False

# ---- NBT / servers.dat ----
def _nbt_string(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b

def make_servers_dat(server_name: str, server_ip: str) -> bytes:
    """Минимальный NBT-файл servers.dat с одним сервером."""
    out = b"\x0a" + _nbt_string("")                                           # Root compound
    out += b"\x09" + _nbt_string("servers") + b"\x0a" + struct.pack(">i", 1)   # List<Compound> len=1
    out += b"\x08" + _nbt_string("name") + _nbt_string(server_name)            # TAG_String name
    out += b"\x08" + _nbt_string("ip")   + _nbt_string(server_ip)              # TAG_String ip
    out += b"\x08" + _nbt_string("icon") + _nbt_string("")                     # TAG_String icon
    out += b"\x01" + _nbt_string("acceptTextures") + b"\x01"                   # TAG_Byte
    out += b"\x00"                                                             # end server compound
    out += b"\x00"                                                             # end root compound
    return out

def has_optifine(mods_dir) -> bool:
    """Проверяет, есть ли OptiFine в папке с модами."""
    mods_dir = Path(mods_dir)
    if not mods_dir.exists(): return False
    for f in mods_dir.glob("*.jar"):
        if "optifine" in f.name.lower():
            return True
    return False

# ---- Modrinth (моды для оптимизации) ----
MODRINTH_UA = f"LunLauncher/{VERSION} (support@lunlauncher.xyz)"

def modrinth_install(slug: str, game_version: str, loader: str, mods_dir, setStatus=None) -> tuple[bool, str]:
    """Скачивает мод с Modrinth. Возвращает (успех, текст_ошибки)."""
    mods_dir = Path(mods_dir)
    mods_dir.mkdir(parents=True, exist_ok=True)
    marker = mods_dir / f".{slug}.installed"

    if marker.exists() and list(mods_dir.glob("*.jar")):
        return True, ""

    if marker.exists():
        try: marker.unlink()
        except OSError: pass

    try:
        api = f"https://api.modrinth.com/v2/project/{slug}/version"
        req = urllib.request.Request(api, headers={"User-Agent": MODRINTH_UA})
        with urllib.request.urlopen(req, timeout=30) as r: # Увеличен таймаут
            versions = json.loads(r.read())

        for v in versions:
            if game_version not in v.get("game_versions", []): continue
            if loader not in v.get("loaders", []): continue
            files = v.get("files", [])
            primary = next((f for f in files if f.get("primary")), files[0] if files else None)
            if not primary: continue
            dest = mods_dir / primary["filename"]
            if dest.exists():
                marker.touch(); return True, ""
            
            if setStatus:
                setStatus(f"Скачивание {primary['filename']}…")
                
            req2 = urllib.request.Request(primary["url"], headers={"User-Agent": MODRINTH_UA})
            with urllib.request.urlopen(req2, timeout=60) as r2, open(dest, "wb") as f:
                shutil.copyfileobj(r2, f)
            marker.touch()
            print(f"[Modrinth] OK: {slug} → {dest.name}")
            return True, ""
            
        msg = f"нет версии для {loader} {game_version}"
        print(f"[Modrinth] {slug}: {msg}")
        return False, msg

    except ConnectionResetError:
        msg = "Соединение сброшено (Включите VPN!)"
        print(f"[Modrinth] {slug}: {msg}")
        return False, msg
    except urllib.error.HTTPError as e:
        msg = f"HTTP {e.code} {e.reason}"
        print(f"[Modrinth] {slug}: {msg}")
        return False, msg
    except urllib.error.URLError as e:
        if "10054" in str(e) or "Connection reset" in str(e):
            msg = "Соединение сброшено (Включите VPN!)"
        else:
            msg = f"Сеть: {e.reason}"
        print(f"[Modrinth] {slug}: {msg}")
        return False, msg
    except Exception as e:
        msg = f"Ошибка: {e}"
        print(f"[Modrinth] {slug}: {msg}")
        return False, msg

def instance_dir(game_dir, build) -> Path:
    """Отдельная папка сборки: saves, mods, config, options.txt и т.д.
    Общие версии/библиотеки/ассеты лежат в game_dir и не дублируются."""
    name = str(build.get("instance_name", build.get("name", "build")))
    safe = "".join(c if (c.isalnum() or c in " _-.") else "_" for c in name).strip(" .") or "build"
    return Path(game_dir) / "instances" / safe

def offline_uuid(name: str) -> str:
    d = hashlib.md5(f"OfflinePlayer:{name}".encode("utf-8")).digest()
    return str(uuid.UUID(bytes=d, version=3))


# Зимняя палитра: старые фиолетовые цвета сборок из config.json -> ледяные
_OLD2ICE = {"#8b5cf6":"#E11D48","#a855f7":"#FBBF24","#6d28d9":"#9F1239","#4c1d95":"#14532D",
            "#c084fc":"#FDE68A","#7c3aed":"#16A34A","#9333ea":"#F59E0B","#3b0764":"#166534",
            "#2e1065":"#7F1D1D","#1e1b4b":"#064E3B"}
_OLD2ICE.update({"#38bdf8":"#E11D48","#7dd3fc":"#FBBF24","#0284c7":"#9F1239","#0c4a6e":"#14532D",
                 "#bae6fd":"#FDE68A","#0ea5e9":"#16A34A","#22d3ee":"#F59E0B","#164e63":"#166534",
                 "#172554":"#7F1D1D","#1e3a5f":"#064E3B"})
def winter(c): return _OLD2ICE.get(str(c).lower(), c)

class Snow(QWidget):
    """Прозрачный слой со снегопадом поверх окна (мышь пропускает)."""
    def __init__(self, parent, n=70):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.flakes = []; self.n = n; self.t = 0.0
        self.timer = QTimer(self); self.timer.timeout.connect(self.step)
    def _new(self, top=False):
        w = max(self.width(), 1); h = max(self.height(), 1)
        r = random.choice((1.3, 1.6, 2.0, 2.4, 3.2))
        return [random.uniform(0, w), (-10 if top else random.uniform(0, h)), r,
                random.uniform(.5, 1.0) * (0.6 + r * .35), random.uniform(0, 6.28)]
    def start(self):
        if not self.flakes: self.flakes = [self._new() for _ in range(self.n)]
        self.show(); self.raise_(); self.timer.start(40)
    def stop(self): self.timer.stop(); self.hide()
    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.flakes: self.flakes = [self._new() for _ in range(self.n)]
    def step(self):
        self.t += .04; h = self.height(); w = self.width()
        for f in self.flakes:
            f[1] += f[3]; f[0] += math.sin(self.t + f[4]) * .5
            if f[1] > h + 6: f[:] = self._new(True)
            if f[0] < -6: f[0] = w + 4
            elif f[0] > w + 6: f[0] = -4
        self.update()
    def paintEvent(self, _):
        p = QPainter(self); p.setRenderHint(QPainter.RenderHint.Antialiasing); p.setPen(Qt.PenStyle.NoPen)
        for x, y, r, _s, _ph in self.flakes:
            p.setBrush(QColor(255, 255, 255, int(70 + r * 45)))
            p.drawEllipse(QPointF(x, y), r, r)

class Garland(QWidget):
    """Мигающая новогодняя гирлянда."""
    COLS = ("#EF4444", "#FBBF24", "#22C55E", "#38BDF8", "#F472B6")
    def __init__(self):
        super().__init__(); self.setFixedHeight(28); self.tick = 0
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.timer = QTimer(self); self.timer.timeout.connect(self._t)
    def start(self): self.show(); self.timer.start(450)
    def stop(self): self.timer.stop(); self.hide()
    def _t(self): self.tick += 1; self.update()
    def paintEvent(self, _):
        p = QPainter(self); p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = self.width(); n = max(1, w // 90); sw = w / n; i = 0
        p.setPen(QPen(QColor("#4B3A1A"), 2)); p.setBrush(Qt.BrushStyle.NoBrush)
        for k in range(n):
            x0 = k * sw; x1 = x0 + sw
            path = QPainterPath(QPointF(x0, 2)); path.quadTo(QPointF((x0 + x1) / 2, 20), QPointF(x1, 2))
            p.drawPath(path)
        p.setPen(Qt.PenStyle.NoPen)
        for k in range(n):
            x0 = k * sw
            for j in range(1, 5):
                t = j / 5; x = x0 + sw * t; y = 2 + 36 * t * (1 - t)
                c = QColor(self.COLS[i % len(self.COLS)]); on = (i + self.tick) % 3 != 0; i += 1
                p.setBrush(QColor("#2a2a2a")); p.drawRect(int(x - 2), int(y), 4, 4)
                if on:
                    g = QColor(c); g.setAlpha(60); p.setBrush(g); p.drawEllipse(QPointF(x, y + 9), 9, 9)
                    p.setBrush(c)
                else:
                    d = QColor(c); d.setAlpha(110); p.setBrush(d)
                p.drawEllipse(QPointF(x, y + 9), 4.2, 5)

class Moon(QWidget):
    def __init__(self, size=22):
        super().__init__(); self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    def paintEvent(self, _):
        p = QPainter(self); p.setRenderHint(QPainter.RenderHint.Antialiasing); w = self.width()
        a = QPainterPath(); a.addEllipse(QPointF(w/2, w/2), w*.42, w*.42)
        b = QPainterPath(); b.addEllipse(QPointF(w*.66, w*.4), w*.36, w*.36)
        g = QLinearGradient(0, 0, w, w)
        g.setColorAt(0, QColor("#FEF3C7")); g.setColorAt(1, QColor("#FBBF24"))
        p.fillPath(a.subtracted(b), QBrush(g))

class GBtn(QPushButton):
    peak = 28
    def __init__(self, text, cls="primary"):
        super().__init__(text); self.setProperty("cls", cls)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fx = glow(self, 0)
        self.an = QPropertyAnimation(self.fx, b"blurRadius", self); self.an.setDuration(250)
    def enterEvent(self, e):
        self.an.stop(); self.an.setEndValue(self.peak); self.an.start(); super().enterEvent(e)
    def leaveEvent(self, e):
        self.an.stop(); self.an.setEndValue(0); self.an.start(); super().leaveEvent(e)

class PlayBtn(GBtn):
    def __init__(self, text):
        super().__init__(text, "play"); self.an.setDuration(1100); self.an.setLoopCount(-1)
    def enterEvent(self, e):
        if not self.isEnabled(): return
        self.an.stop(); self.an.setStartValue(15); self.an.setKeyValueAt(.5, 50)
        self.an.setEndValue(15); self.an.start()
    def leaveEvent(self, e):
        self.an.stop(); self.fx.setBlurRadius(0)
    def changeEvent(self, e):
        if e.type() == e.Type.EnabledChange and not self.isEnabled():
            self.an.stop(); self.fx.setBlurRadius(0)
        super().changeEvent(e)

class TitleBar(QFrame):
    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            wh = self.window().windowHandle()
            if wh: wh.startSystemMove()
    def mouseDoubleClickEvent(self, e): self.window().toggle_max()

class Card(QFrame):
    def __init__(self, i, b, pick, on_delete=None, on_open_mods=None, on_edit=None, on_reset=None):
        super().__init__(); self.setObjectName("card"); self.setProperty("sel", False)
        self.setCursor(Qt.CursorShape.PointingHandCursor); self.i, self.pick = i, pick
        l = QVBoxLayout(self); l.setContentsMargins(0, 0, 0, 0); l.setSpacing(0)
        cv = QLabel("▣"); cv.setAlignment(Qt.AlignmentFlag.AlignCenter); cv.setFixedHeight(84)
        cv.setStyleSheet(f"background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 {b['colors'][0]},stop:1 {b['colors'][1]});"
                         "border-top-left-radius:12px;border-top-right-radius:12px;font-size:32px;color:rgba(255,255,255,217)")
        body = QVBoxLayout(); body.setContentsMargins(12, 10, 12, 12); body.setSpacing(2)
        n = QLabel(b['name']); n.setStyleSheet("font-weight:700;font-size:14px")
        
        loader_name = b.get('loader', 'vanilla').capitalize()
        if b.get('loader_version'): loader_name += f" {b['loader_version']}"
        v = QLabel(f"MC {b['version']} ({loader_name})"); v.setStyleSheet("color:#FDE68A;font-size:11px")
        
        btn_row = QHBoxLayout()
        btn_row.setSpacing(4)
        self.btn = QPushButton("Выбрать"); self.btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn.clicked.connect(lambda: pick(i))
        btn_row.addWidget(self.btn)
        
        if on_open_mods:
            mods_btn = QPushButton("📁"); mods_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            mods_btn.setToolTip("Открыть папку с модами")
            mods_btn.clicked.connect(lambda: on_open_mods(self.i))
            btn_row.addWidget(mods_btn)
            
        body.addWidget(n); body.addWidget(v); body.addSpacing(6); body.addLayout(btn_row)
        
        if on_edit is not None:
            edit_b = QPushButton("✎ Изменить сборку")
            edit_b.clicked.connect(lambda: on_edit(self.i))
            body.addWidget(edit_b)
        if on_reset is not None:
            reset_b = QPushButton("Сбросить моды")
            reset_b.clicked.connect(lambda: on_reset(self.i))
            body.addWidget(reset_b)
        if on_delete is not None:
            del_b = QPushButton("Удалить сборку")
            del_b.setCursor(Qt.CursorShape.PointingHandCursor)
            del_b.setStyleSheet("color:#FDA4AF;background:transparent;border:0;font-size:11px;padding:4px")
            del_b.clicked.connect(lambda: on_delete(self.i))
            body.addWidget(del_b)
        l.addWidget(cv); l.addLayout(body)

    def mousePressEvent(self, e): self.pick(self.i)
    def set_sel(self, on):
        self.setProperty("sel", on); self.btn.setText("Выбрано" if on else "Выбрать")
        self.setGraphicsEffect(glow(self, 28) if on else None)
        self.style().unpolish(self); self.style().polish(self)

def label(t, name=None):
    l = QLabel(t)
    if name: l.setObjectName(name)
    return l

class BuildDialog(QDialog):
    sig_versions = pyqtSignal(list)
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Новая сборка"); self.setModal(True); self.resize(440, 420)
        l = QVBoxLayout(self); l.setContentsMargins(22, 22, 22, 22); l.setSpacing(12)

        l.addWidget(label("Название", "lab"))
        self.name = QLineEdit(); self.name.setPlaceholderText("Например, My Modpack")
        l.addWidget(self.name)

        l.addWidget(label("Версия Minecraft", "lab"))
        self.version = QComboBox(); self.version.addItems(VERSIONS)
        self.version.setCurrentText("1.20.1")
        self.sig_versions.connect(self._set_versions)
        threading.Thread(target=self._load_versions, daemon=True).start()
        l.addWidget(self.version)

        l.addWidget(label("Загрузчик модов", "lab"))
        self.loader = QComboBox(); self.loader.addItems(["Vanilla", "Fabric", "Forge", "NeoForge"])
        self.loader.setCurrentText("Forge")
        l.addWidget(self.loader)

        l.addWidget(label("Градиент", "lab"))
        grid = QGridLayout(); grid.setSpacing(6)
        self.color_btns = []; self.selected_color = [0]
        for i, (c1, c2) in enumerate(COLORS):
            b = QPushButton(); b.setFixedSize(48, 36)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _, k=i: self._pick_color(k))
            self.color_btns.append(b)
            grid.addWidget(b, i // 4, i % 4)
        l.addLayout(grid)
        self._pick_color(0)

        l.addStretch()
        row = QHBoxLayout()
        cancel = GBtn("Отмена", "ghost"); cancel.clicked.connect(self.reject)
        ok = GBtn("Создать"); ok.clicked.connect(self._accept)
        row.addStretch(); row.addWidget(cancel); row.addWidget(ok)
        l.addLayout(row)

    def _load_versions(self):
        try: self.sig_versions.emit(fetch_game_versions())
        except (Exception, RuntimeError): pass

    def _set_versions(self, versions):
        current = self.version.currentText()
        self.version.clear(); self.version.addItems(versions)
        if self.version.findText(current) < 0: self.version.addItem(current)
        self.version.setCurrentText(current)

    def _pick_color(self, idx):
        self.selected_color[0] = idx
        for k, (c1, c2) in enumerate(COLORS):
            border = "3px solid #fff" if k == idx else "2px solid rgba(251,191,36,60)"
            self.color_btns[k].setStyleSheet(
                f"QPushButton{{background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 {c1},stop:1 {c2});"
                f"border-radius:8px;border:{border};}}")

    def _accept(self):
        if not (2 <= len(self.name.text().strip()) <= 32):
            QMessageBox.warning(self, "Ошибка", "Название: 2–32 символа"); return
        self.accept()

    def result_data(self):
        c1, c2 = COLORS[self.selected_color[0]]
        return {"name": self.name.text().strip(),
                "version": self.version.currentText(),
                "loader": self.loader.currentText().lower(),
                "colors": [c1, c2]}

class EditBuildDialog(QDialog):
    def __init__(self, parent, build):
        super().__init__(parent)
        self.setWindowTitle("Изменить сборку"); self.resize(440, 280)
        l = QVBoxLayout(self)
        l.addWidget(label("Название сборки", "lab"))
        self.name = QLineEdit(build["name"]); self.name.setMaxLength(32); l.addWidget(self.name)
        loader = build.get("loader", "vanilla")
        l.addWidget(label(f"Minecraft {build['version']} · {loader.capitalize()}", "sub"))
        l.addWidget(label("Версия загрузчика", "lab"))
        self.loader_version = QLineEdit(str(build.get("loader_version") or ""))
        self.loader_version.setPlaceholderText("Пусто — последняя совместимая версия")
        self.loader_version.setEnabled(loader != "vanilla"); l.addWidget(self.loader_version)
        hint = label("Например: 47.4.10 для Forge 1.20.1. Моды должны быть совместимы с выбранной версией.", "sub")
        hint.setWordWrap(True); l.addWidget(hint)
        row = QHBoxLayout(); cancel = GBtn("Отмена", "ghost"); cancel.clicked.connect(self.reject)
        save = GBtn("Сохранить"); save.clicked.connect(self.validate)
        row.addWidget(cancel); row.addWidget(save); l.addLayout(row)

    def validate(self):
        if not 2 <= len(self.name.text().strip()) <= 32:
            QMessageBox.warning(self, "Ошибка", "Название: 2–32 символа"); return
        v = self.loader_version.text().strip()
        if v and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+\-]{0,79}", v):
            QMessageBox.warning(self, "Ошибка", "Некорректная версия загрузчика"); return
        self.accept()

class AddServerDialog(QDialog):
    def __init__(self, parent=None, default_ip="", default_name=""):
        super().__init__(parent)
        self.setWindowTitle("Добавить сервер"); self.setModal(True); self.resize(400, 260)
        l = QVBoxLayout(self); l.setContentsMargins(22, 22, 22, 22); l.setSpacing(12)

        l.addWidget(label("Название сервера", "lab"))
        self.name = QLineEdit(default_name); self.name.setPlaceholderText("Мой сервер")
        l.addWidget(self.name)

        l.addWidget(label("IP адрес (порт через : )", "lab"))
        self.ip = QLineEdit(default_ip); self.ip.setPlaceholderText("play.example.com:25565")
        l.addWidget(self.ip)

        l.addWidget(label("Быстрый выбор:", "lab"))
        btn_row = QHBoxLayout()
        kc_btn = GBtn("LunCraftBeta", "ghost")
        kc_btn.clicked.connect(lambda: (self.name.setText("LunCraftBeta"), self.ip.setText("mc.kineticcraft.ru:25574")))
        btn_row.addWidget(kc_btn); btn_row.addStretch()
        l.addLayout(btn_row)

        l.addStretch()
        row = QHBoxLayout()
        cancel = GBtn("Отмена", "ghost"); cancel.clicked.connect(self.reject)
        ok = GBtn("Добавить"); ok.clicked.connect(self._accept)
        row.addStretch(); row.addWidget(cancel); row.addWidget(ok)
        l.addLayout(row)

    def _accept(self):
        if not self.name.text().strip() or not self.ip.text().strip():
            QMessageBox.warning(self, "Ошибка", "Заполните название и IP"); return
        self.accept()

    def result_data(self):
        return {"name": self.name.text().strip(), "ip": self.ip.text().strip()}

def _ver_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:4]) or (0,)

def update_open(req, timeout):
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    url = req.full_url
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError("Обновления доступны только по HTTPS")
    response = opener.open(req, timeout=timeout)
    if urllib.parse.urlsplit(response.geturl()).scheme != "https":
        response.close(); raise ValueError("Небезопасная ссылка обновления")
    return response


def fetch_latest_release():
    """Спрашивает сайт о последнем релизе. Возвращает dict(version, download, download_py, notes) или None."""
    req = lambda u: urllib.request.Request(u, headers={"User-Agent": f"LunLauncher/{VERSION}", "Cache-Control": "no-cache"})
    candidates = []
    try:
        with update_open(req(UPDATE_JSON_URL + f"?t={int(time.time())}"), timeout=8) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        if d.get("version"): candidates.append(d)
    except Exception:
        pass
    try:
        with update_open(req("https://lunlauncher-3efaf-default-rtdb.europe-west1.firebasedatabase.app/releases.json"), timeout=8) as r:
            releases = json.load(r) or {}
        for item in releases.values():
            if isinstance(item,dict) and not item.get("future") and item.get("version") and str(item.get("url", "")).startswith("https://"):
                candidates.append({"version":item["version"],"download":item["url"],"notes":item.get("note","")})
    except Exception:
        record_error(traceback.format_exc())
    if candidates: return max(candidates,key=lambda x:_ver_tuple(x["version"]))
    try:  # запасной вариант: ищем версию в тексте главной страницы сайта
        with update_open(req(SITE_URL), timeout=8) as r:
            html = r.read().decode("utf-8", "replace")
        m = re.search(r'data-version=["\']v?(\d+(?:\.\d+){1,3})', html) or \
            re.search(r"(?:верси[яи]|version|v)\s*[:\-]?\s*v?(\d+\.\d+\.\d+(?:\.\d+)?)", html, re.I)
        if m: return {"version": m.group(1)}
    except Exception:
        pass
    return None

class UpdateDialog(QDialog):
    sig_prog = pyqtSignal(int)
    sig_fin = pyqtSignal(str)   # пустая строка = успех, иначе текст ошибки

    def __init__(self, parent, info):
        super().__init__(parent); self.info = info
        self.setWindowTitle("Обновление LunLauncher"); self.setModal(True)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.WindowTitleHint | Qt.WindowType.WindowCloseButtonHint)
        self.setMinimumWidth(420)
        self.setStyleSheet("QDialog{background:#10261B;} QLabel{background:transparent;}")
        l = QVBoxLayout(self); l.setContentsMargins(26, 22, 26, 22); l.setSpacing(10)
        t = QLabel("ДОСТУПНО НОВОЕ ОБНОВЛЕНИЕ"); t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        t.setStyleSheet("font-size:18px;font-weight:900;color:#FBBF24;letter-spacing:1px")
        v = QLabel(f"ВЕРСИЯ: {info['version']}"); v.setAlignment(Qt.AlignmentFlag.AlignCenter)
        v.setStyleSheet("font-size:15px;font-weight:800;color:#FEF3C7")
        cur = QLabel(f"Установлена: {VERSION}"); cur.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cur.setStyleSheet("font-size:11px;color:#FDE68A")
        l.addWidget(t); l.addWidget(v); l.addWidget(cur)
        if info.get("notes"):
            n = QLabel(str(info["notes"])); n.setWordWrap(True)
            n.setStyleSheet("font-size:12px;color:#FEF3C7;padding-top:6px"); l.addWidget(n)
        self.bar = QProgressBar(); self.bar.setRange(0, 100); self.bar.hide(); l.addWidget(self.bar)
        self.msg = QLabel(""); self.msg.setWordWrap(True); self.msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.msg.setStyleSheet("font-size:12px;color:#FDA4AF"); l.addWidget(self.msg)
        row = QHBoxLayout(); row.setSpacing(10)
        self.no_b = GBtn("Обновить позже", "ghost"); self.no_b.clicked.connect(self.reject)
        self.yes_b = GBtn("Обновить сейчас", "primary"); self.yes_b.clicked.connect(self.start)
        row.addWidget(self.no_b); row.addWidget(self.yes_b); l.addSpacing(6); l.addLayout(row)
        self.sig_prog.connect(self.bar.setValue); self.sig_fin.connect(self._finished)

    def start(self):
        frozen = bool(getattr(sys, "frozen", False))
        url = self.info.get("download") if frozen else (self.info.get("download_py"))
        if not url:  # ссылки на файл нет — открываем сайт
            webbrowser.open(self.info.get("page") or SITE_URL); self.reject(); return
        self.yes_b.setEnabled(False); self.no_b.setEnabled(False)
        self.bar.show(); self.msg.setStyleSheet("font-size:12px;color:#FDE68A"); self.msg.setText("Скачиваю обновление...")
        threading.Thread(target=self._download, args=(url, frozen), daemon=True).start()

    def _download(self, url, frozen):
        try:
            target = Path(sys.executable if frozen else os.path.abspath(sys.argv[0]))
            new = target.with_name(target.name + ".new")
            req = urllib.request.Request(url, headers={"User-Agent": f"LunLauncher/{VERSION}"})
            with update_open(req, timeout=30) as r, open(new, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0); done = 0
                while True:
                    chunk = r.read(65536)
                    if not chunk: break
                    f.write(chunk); done += len(chunk)
                    if total: self.sig_prog.emit(int(done * 100 / total))
            data = new.read_bytes()
            expected = self.info.get("sha256" if frozen else "sha256_py")
            if expected and hashlib.sha256(data).hexdigest().lower() != str(expected).lower():
                raise ValueError("Контрольная сумма обновления не совпадает")
            if frozen:
                if len(data) < 1_000_000 or data[:2] != b"MZ": raise Exception("скачанный файл не похож на лаунчер")
            else:
                compile(data, "launcher", "exec")  # проверяем, что это корректный Python
            self.sig_prog.emit(100)
            if frozen and os.name == "nt":
                bat = Path(os.environ.get("TEMP", str(target.parent))) / "lunlauncher_update.bat"
                bat.write_text(
                    "@echo off\r\ntimeout /t 2 /nobreak >nul\r\n:retry\r\n"
                    f'move /y "{new}" "{target}" >nul 2>&1\r\nif errorlevel 1 (timeout /t 1 /nobreak >nul & goto retry)\r\n'
                    f'start "" "{target}"\r\n(goto) 2>nul & del "%~f0"\r\n', encoding="cp866", errors="replace")
                subprocess.Popen(["cmd", "/c", str(bat)], creationflags=0x08000000 | 0x00000008, close_fds=True)
            else:
                os.replace(new, target)
                args = [sys.executable] if frozen else [sys.executable, str(target)]
                subprocess.Popen(args, close_fds=True)
            self.sig_fin.emit("")
        except Exception as e:
            self.sig_fin.emit(str(e) or e.__class__.__name__)

    def _finished(self, err):
        if not err:
            self.msg.setText("Готово! Перезапускаю лаунчер..."); QTimer.singleShot(400, QApplication.quit); return
        self.msg.setStyleSheet("font-size:12px;color:#FDA4AF")
        self.msg.setText(f"Не удалось обновиться: {err}")
        self.bar.hide(); self.no_b.setEnabled(True); self.yes_b.setEnabled(True); self.yes_b.setText("Повторить")

class Launcher(QWidget):
    sig_update = pyqtSignal(object)
    sig_status = pyqtSignal(str)
    sig_progress = pyqtSignal(int, int)
    sig_done = pyqtSignal(bool, str)
    sig_net = pyqtSignal(bool)
    sig_closed = pyqtSignal()
    sig_crash = pyqtSignal(str)
    sig_install_error = pyqtSignal(str)
    sig_warn = pyqtSignal(str, str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("LunLauncher"); self.resize(1120, 720); self.setMinimumSize(900, 600)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self.cfg = self.load()
        # --- аккаунты (мульти-аккаунт) + миграция старого одиночного ника ---
        self.accounts = self.cfg.setdefault("accounts", [])
        # убираем остатки Microsoft-аккаунтов из прошлой версии
        self.accounts[:] = [a for a in self.accounts if a.get("type", "offline") == "offline"]
        if self.cfg.get("nick") and not self.accounts:
            self.accounts.append({"type": "offline", "name": self.cfg["nick"]})
            self.cfg["active"] = 0
        self.cfg.pop("nick", None)
        act = self.cfg.get("active")
        if not self.cfg.get("remember", True): act = None
        elif act is None and self.accounts: act = 0
        self.active = act if isinstance(act, int) and 0 <= act < len(self.accounts) else None
        self.user = self.accounts[self.active]["name"] if self.active is not None else None
        self.builds = self._all_builds()
        self.sel = 0; self.busy = False
        self._bar_max = 100
        self._net_checking = False
        
        # Инициализация Discord RPC
        self.rpc = DiscordRPC(DISCORD_CLIENT_ID)

        self.sig_status.connect(self.status)
        self.sig_progress.connect(self._on_progress)
        self.sig_done.connect(self._on_done)
        self.sig_net.connect(self._on_net_result)
        self.sig_closed.connect(self._on_game_closed)
        self.sig_crash.connect(self._on_crash)
        self.sig_install_error.connect(self._on_install_error)
        self.sig_warn.connect(self._on_warn)
        self.running = 0  # счётчик запущенных окон игры

        outer = QVBoxLayout(self); outer.setContentsMargins(0, 0, 0, 0)
        root = QFrame(); root.setObjectName("root"); outer.addWidget(root)
        col = QVBoxLayout(root); col.setContentsMargins(0, 0, 0, 0); col.setSpacing(0)
        col.addWidget(self.build_top())
        self.garland = Garland(); col.addWidget(self.garland)
        mid = QHBoxLayout(); mid.setSpacing(0)
        self.stack = QStackedWidget(); self.stack.setStyleSheet("background:transparent")
        # страницы: 0 Главная, 1 Сборки, 2 Аккаунты, 3 Настройки
        for pg in (self.page_home(), self.page_builds(), self.page_account(), self.page_settings()):
            self.stack.addWidget(pg)
        mid.addWidget(self.stack, 1); mid.addWidget(self.build_side())
        col.addLayout(mid, 1); col.addWidget(self.build_bar()); col.addWidget(self.build_foot())
        self.apply_theme()
        self.refresh_user(); self.pick(0)
        self.snow = Snow(self)
        if self.cfg.get("snow", True): self.snow.start(); self.garland.start()
        else: self.garland.stop()
        self.ny_t = QTimer(self); self.ny_t.timeout.connect(self.update_ny); self.ny_t.start(60000); self.update_ny()
        # поздравление ровно в 00:00 1 января 2027 (проверка раз в секунду)
        self.ny_chk = QTimer(self); self.ny_chk.timeout.connect(self.check_midnight); self.ny_chk.start(1000)
        
        self.net_t = QTimer(self); self.net_t.timeout.connect(self.check_net)
        self.net_t.start(10000) 
        self.check_net()
        self._enable_edge_resize()
        # проверка обновлений на сайте при запуске
        self.sig_update.connect(self._show_update)
        self._update_checking = False
        QTimer.singleShot(1500, self.check_updates)

    def check_updates(self, manual=False):
        if self._update_checking: return
        self._update_checking = True
        threading.Thread(target=self._check_update_worker, args=(manual,), daemon=True).start()

    def _check_update_worker(self, manual=False):
        info = fetch_latest_release()
        self.sig_update.emit((info, manual))

    def _show_update(self, result):
        self._update_checking = False
        info, manual = result
        if info and _ver_tuple(info.get("version")) > _ver_tuple(VERSION):
            if self.busy or self.running:
                if manual: QMessageBox.information(self, "Обновление", "Закройте игру перед обновлением.")
                return
            UpdateDialog(self, info).exec()
        elif manual:
            QMessageBox.information(self, "Обновление", "Установлена актуальная версия." if info else "Не удалось проверить обновления. Проверьте подключение к сайту.")

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "snow"): self.snow.setGeometry(self.rect()); self.snow.raise_()

    # ---- изменение размера безрамочного окна за любой край/угол ----
    RESIZE_EDGE = 7
    def _edges_at(self, gp):
        if self.isMaximized() or self.isFullScreen(): return Qt.Edge(0)
        p = self.mapFromGlobal(gp); r = self.rect(); m = self.RESIZE_EDGE; e = Qt.Edge(0)
        if p.x() <= m: e |= Qt.Edge.LeftEdge
        elif p.x() >= r.width() - m: e |= Qt.Edge.RightEdge
        if p.y() <= m: e |= Qt.Edge.TopEdge
        elif p.y() >= r.height() - m: e |= Qt.Edge.BottomEdge
        return e

    def _set_resize_cursor(self, edges):
        E = Qt.Edge; C = Qt.CursorShape
        if not edges:
            if self._edge_cursor: QApplication.restoreOverrideCursor(); self._edge_cursor = False
            return
        if edges in (E.LeftEdge | E.TopEdge, E.RightEdge | E.BottomEdge): shape = C.SizeFDiagCursor
        elif edges in (E.RightEdge | E.TopEdge, E.LeftEdge | E.BottomEdge): shape = C.SizeBDiagCursor
        elif edges in (E.LeftEdge, E.RightEdge): shape = C.SizeHorCursor
        else: shape = C.SizeVerCursor
        if self._edge_cursor: QApplication.changeOverrideCursor(shape)
        else: QApplication.setOverrideCursor(shape); self._edge_cursor = True

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress) and isinstance(obj, QWidget) and obj.window() is self:
            edges = self._edges_at(ev.globalPosition().toPoint())
            if t == QEvent.Type.MouseMove:
                if not (ev.buttons() & Qt.MouseButton.LeftButton): self._set_resize_cursor(edges)
            elif ev.button() == Qt.MouseButton.LeftButton and edges:
                wh = self.windowHandle()
                if wh: wh.startSystemResize(edges); return True
        elif t == QEvent.Type.Leave and obj is self:
            self._set_resize_cursor(Qt.Edge(0))
        return False

    def _enable_edge_resize(self):
        self._edge_cursor = False
        self.setMouseTracking(True)
        for w in self.findChildren(QWidget): w.setMouseTracking(True)
        QApplication.instance().installEventFilter(self)

    def _all_builds(self):
        result = [dict(b) for b in DEFAULT_BUILDS]
        overrides = self.cfg.get("default_build_overrides", {})
        for i, b in enumerate(result):
            patch = overrides.get(str(i), {})
            if isinstance(patch, dict):
                b.update({k: v for k, v in patch.items() if k in ("name", "loader_version") or (k == "instance_name" and i not in (0, len(DEFAULT_BUILDS)-1))})
        for b in self.cfg.get("custom_builds", []):
            if isinstance(b, list) and len(b) == 4:
                result.append({"name": b[0], "version": b[1], "loader": "vanilla", "colors": [winter(b[2]), winter(b[3])]})
            elif isinstance(b, dict):
                b = dict(b)
                if isinstance(b.get("colors"), list): b["colors"] = [winter(c) for c in b["colors"]]
                result.append(b)
        for i, b in enumerate(result):
            if i != 0:
                b.pop("auto_mods", None)
                b.pop("mods_url", None)
        return result

    def load(self):
        try: return json.loads(CFG.read_text("utf-8"))
        except Exception: return {}

    def save_cfg(self):
        try:
            CFG.parent.mkdir(parents=True, exist_ok=True)
            CFG.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), "utf-8")
        except OSError: pass

    def build_top(self):
        t = TitleBar(); t.setObjectName("top"); t.setFixedHeight(46)
        l = QHBoxLayout(t); l.setContentsMargins(16, 0, 10, 0)
        name = QLabel("LunLauncher 🎄"); name.setStyleSheet("font-size:17px;font-weight:800;color:#FEF3C7")
        l.addWidget(Moon(24)); l.addSpacing(6); l.addWidget(name); l.addStretch()
        ny = self.ny_banner = QLabel("✨ С наступающим Новым 2027 годом! ✨")
        ny.setStyleSheet("font-size:15px;font-weight:800;color:#FBBF24;letter-spacing:1px")
        l.addWidget(ny); l.addStretch()
        for sym, cls, fn in (("—", "win", self.showMinimized), ("▢", "win", self.toggle_max), ("✕", "win close", self.close)):
            b = QPushButton(sym); b.setProperty("cls", cls.split()[0])
            b.setCursor(Qt.CursorShape.PointingHandCursor); b.clicked.connect(fn)
            if "close" in cls: b.setStyleSheet("QPushButton:hover{background:#EF4444;color:#fff}")
            l.addWidget(b)
        return t

    def toggle_max(self):
        self.showNormal() if self.isMaximized() else self.showMaximized()

    def go(self, i):
        self.stack.setCurrentIndex(i); self.tabs[i].setChecked(True)

    def build_side(self):
        s = QFrame(); s.setObjectName("side"); s.setFixedWidth(232)
        _sl = QVBoxLayout(s); _sl.setContentsMargins(0, 0, 0, 0)
        _sc = QScrollArea(); _sc.setWidgetResizable(True); _sc.setFrameShape(QFrame.Shape.NoFrame)
        _sc.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        _sc.setStyleSheet("QScrollArea{background:transparent;border:0;} QScrollArea>QWidget>QWidget{background:transparent;}")
        _inner = QWidget(); _inner.setObjectName("sideInner"); _inner.setStyleSheet("#sideInner{background:transparent;}")
        _sc.setWidget(_inner); _sl.addWidget(_sc)
        l = QVBoxLayout(_inner); l.setContentsMargins(14, 12, 14, 12); l.setSpacing(6)
        logo = QLabel("LUNLAUNCHER"); logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo.setStyleSheet("font-size:23px;font-weight:900;color:#FBBF24;letter-spacing:2px")
        sub = QLabel("ЛАУНЧЕР ДЛЯ MINECRAFT"); sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub.setStyleSheet("font-size:10px;color:#FDE68A;letter-spacing:1px")
        l.addWidget(logo); l.addWidget(sub); l.addSpacing(10)
        self.grp = QButtonGroup(self); self.tabs = []
        for i, t in enumerate(("🏠   ГЛАВНАЯ", "▦   СБОРКИ", "🎁   АККАУНТЫ", "⚙   НАСТРОЙКИ")):
            b = GBtn(t, "side"); b.setCheckable(True)
            b.clicked.connect(lambda _, k=i: self.go(k))
            self.grp.addButton(b); l.addWidget(b); self.tabs.append(b)
        self.tabs[0].setChecked(True)
        l.addSpacing(10)

        self.mods_btn = GBtn("📁   ОТКРЫТЬ МОДЫ", "side2")
        self.mods_btn.clicked.connect(self.open_mods); l.addWidget(self.mods_btn)

        self.clean_mods_btn = GBtn("🧹   СБРОСИТЬ МОДЫ", "side2")
        self.clean_mods_btn.setToolTip("Удалить все моды из этой сборки (исправляет вылеты)")
        self.clean_mods_btn.clicked.connect(self.clean_mods); l.addWidget(self.clean_mods_btn)

        self.dl_mods_btn = GBtn("📥   СКАЧАТЬ МОДЫ", "side2")
        self.dl_mods_btn.clicked.connect(self.download_mods); self.dl_mods_btn.hide(); l.addWidget(self.dl_mods_btn)

        self.opt_now_btn = GBtn("⚡   ОПТИМИЗАЦИЯ", "side2")
        self.opt_now_btn.setToolTip("Установить моды оптимизации прямо сейчас")
        self.opt_now_btn.clicked.connect(self.manual_install_optimization)
        self.opt_now_btn.setVisible(self.cfg.get("optimize", False)); l.addWidget(self.opt_now_btn)

        self.srv_now_btn = GBtn("🌐   ДОБАВИТЬ СЕРВЕР", "side2")
        self.srv_now_btn.setToolTip("Добавить сервер в servers.dat прямо сейчас")
        self.srv_now_btn.clicked.connect(self.manual_add_server); l.addWidget(self.srv_now_btn)
        l.addStretch()

        dc = GBtn("💬   НАШ DISCORD", "discord"); dc.setToolTip(DISCORD_URL)
        dc.clicked.connect(lambda: webbrowser.open(DISCORD_URL)); l.addWidget(dc)
        site = GBtn("🌐   НАШ САЙТ", "site"); site.setToolTip(SITE_URL)
        site.clicked.connect(lambda: webbrowser.open(SITE_URL)); l.addWidget(site)
        return s

    def build_bar(self):
        f = QFrame(); f.setObjectName("bar"); f.setFixedHeight(96)
        h = QHBoxLayout(f); h.setContentsMargins(18, 8, 18, 8); h.setSpacing(14)
        g = QGridLayout(); g.setHorizontalSpacing(12); g.setVerticalSpacing(3)
        g.addWidget(QLabel("Аккаунт"), 0, 0); g.addWidget(QLabel("Сборка"), 0, 1)
        self.acc_combo = QComboBox(); self.acc_combo.setMinimumWidth(200)
        self.acc_combo.activated.connect(self._on_acc_combo)
        self.build_combo = QComboBox(); self.build_combo.setMinimumWidth(220)
        self.build_combo.activated.connect(self.pick)
        g.addWidget(self.acc_combo, 1, 0); g.addWidget(self.build_combo, 1, 1)
        self.bar = QProgressBar(); self.bar.setRange(0, 100); self.bar.setTextVisible(False); self.bar.hide()
        g.addWidget(self.bar, 2, 0, 1, 2)
        h.addLayout(g)
        self.play_b = PlayBtn("ВОЙТИ В ИГРУ"); self.play_b.setMinimumWidth(240); self.play_b.setFixedHeight(56)
        self.play_b.clicked.connect(self.play); h.addWidget(self.play_b, 1)
        for sym, tip, fn in (("↻", "Обновить", self.refresh_all), ("📁", "Открыть папку лаунчера", self.open_launcher_dir),
                             ("⚙", "Настройки", lambda: self.go(3))):
            b = QPushButton(sym); b.setProperty("cls", "ico"); b.setFixedSize(46, 46); b.setToolTip(tip)
            b.setCursor(Qt.CursorShape.PointingHandCursor); b.clicked.connect(fn); h.addWidget(b)
        self._fill_build_combo()
        return f

    def _on_acc_combo(self, i):
        if i < len(self.accounts): self.select_account(i)
        else: self.go(2); self._sync_acc_combo()

    def _sync_acc_combo(self):
        c = self.acc_combo; c.clear()
        for a in self.accounts: c.addItem("👤  " + a["name"])
        c.addItem("＋  Добавить аккаунт…")
        c.setCurrentIndex(self.active if self.active is not None else c.count() - 1)

    def _fill_build_combo(self):
        c = self.build_combo; c.clear()
        for b in self.builds: c.addItem(f"{b['name']}  ·  {b['version']}")
        if self.builds: c.setCurrentIndex(min(self.sel, len(self.builds) - 1))

    def refresh_all(self):
        if self.busy: return
        self.check_net()
        self.builds = self._all_builds(); self._rebuild_builds()
        self.pick(self.sel if self.sel < len(self.builds) else 0)
        self.status("Обновлено")

    def copy_ip(self, ip):
        QApplication.clipboard().setText(ip); self.status(f"IP скопирован: {ip}")

    NEWS = (
        ("С наступающим Новым 2027 годом! 🎄", "Праздничное обновление",
         "Команда LunLauncher поздравляет вас с Новым годом! Желаем крутых сборок, лёгких побед "
         "на серверах и отличных каникул. В 00:00 1 января лаунчер сам поздравит вас. 🎁"),
        (f"LunLauncher {VERSION}", "Что нового",
         "• Новый интерфейс: меню справа, выбор аккаунта и сборки внизу рядом с кнопкой запуска.<br>"
         "• Мультиаккаунт: добавляйте несколько ников и переключайтесь одним кликом.<br>"
         "• Новогодняя тема, снегопад и мигающая гирлянда (отключаются в настройках).<br>"
         "• Широкая полоса прокрутки, за которую удобно хвататься мышью."),
        ("Подсказки", "Если что-то пошло не так",
         "Игра вылетает после установки модов? Нажмите «Сбросить моды» справа и запустите заново. "
         "Папку с модами открывает кнопка 📁 внизу. Объём памяти и путь к игре меняются в настройках ⚙."),
    )

    def recommended(self):
        out = []
        for b in self.builds[:len(DEFAULT_BUILDS)]:
            sv = b.get("auto_server")
            if sv: out.append((sv["name"], f"сборка {b['name']} · Minecraft {b['version']}", sv["ip"]))
        return out

    def page_home(self):
        w = QWidget(); l = QVBoxLayout(w); l.setContentsMargins(16, 16, 16, 12); l.setSpacing(12)
        srv = QFrame(); v = QVBoxLayout(srv); v.setContentsMargins(0, 0, 0, 0); v.setSpacing(2)
        hd = QLabel("Рекомендуемые серверы"); hd.setObjectName("srvhead"); v.addWidget(hd)
        for name, desc, ip in self.recommended():
            row = QFrame(); row.setObjectName("srvrow"); row.setStyleSheet("#srvrow{background:rgba(0,0,0,70);}")
            r = QHBoxLayout(row); r.setContentsMargins(14, 7, 8, 7)
            t = QLabel(f"<b>{name}</b> — {desc}"); t.setStyleSheet("color:#FEF3C7;font-size:13px")
            ipb = QPushButton(ip); ipb.setProperty("cls", "ip"); ipb.setCursor(Qt.CursorShape.PointingHandCursor)
            ipb.setToolTip("Нажмите, чтобы скопировать IP")
            ipb.clicked.connect(lambda _=False, ip=ip: self.copy_ip(ip))
            r.addWidget(t, 1); r.addWidget(ipb); v.addWidget(row)
        self.server_ads = srv
        srv.setVisible(self.cfg.get("server_ads", True))
        l.addWidget(srv)

        news = QFrame(); news.setObjectName("news"); news.setStyleSheet("#news{background:rgba(0,0,0,70);border-radius:8px;border:1px solid rgba(251,191,36,140);}")
        nl = QVBoxLayout(news); nl.setContentsMargins(0, 0, 0, 0)
        sc = QScrollArea(); sc.setWidgetResizable(True); sc.setFrameShape(QFrame.Shape.NoFrame)
        sc.setStyleSheet("QScrollArea{background:transparent;border:0;}")
        inner = QWidget(); inner.setStyleSheet("background:transparent;")
        il = QVBoxLayout(inner); il.setContentsMargins(24, 18, 24, 18); il.setSpacing(6)
        for title, date, body in self.NEWS:
            t = QLabel(title); t.setStyleSheet("color:#FBBF24;font-size:20px;font-weight:800")
            d = QLabel(date); d.setStyleSheet("color:#FDE68A;font-size:11px")
            b = QLabel(body); b.setWordWrap(True); b.setTextFormat(Qt.TextFormat.RichText)
            b.setStyleSheet("color:#F3F4F6;font-size:13px")
            il.addWidget(t); il.addWidget(d); il.addWidget(b); il.addSpacing(14)
        il.addStretch(); sc.setWidget(inner); nl.addWidget(sc)
        l.addWidget(news, 1)
        return w

    def build_foot(self):
        f = QFrame(); f.setObjectName("foot"); f.setFixedHeight(34)
        l = QHBoxLayout(f); l.setContentsMargins(18, 0, 18, 0)
        self.dot = QLabel("●"); self.dot.setStyleSheet("color:#FDE68A")
        self.stat = QLabel("Готов к запуску")
        self.net = QLabel("Проверка сети...") 
        self.ny_lbl = QLabel(""); self.ny_lbl.setStyleSheet("color:#FBBF24;font-weight:700")
        self.cnt = QLabel(""); self.cnt.setStyleSheet("color:#FEF3C7;font-weight:700"); self.cnt.hide()
        l.addWidget(self.dot); l.addWidget(self.stat); l.addStretch()
        l.addWidget(self.ny_lbl); l.addSpacing(14); l.addWidget(self.cnt); l.addSpacing(14)
        l.addWidget(QLabel(f"LunLauncher v{VERSION}")); l.addSpacing(14); l.addWidget(self.net)
        return f

    def update_ny(self):
        now = datetime.datetime.now(); ny = datetime.datetime(2027, 1, 1)
        if now >= ny:
            self.ny_lbl.setText("🎄 С Новым 2027 годом!")
            self.ny_banner.setText("✨ С Новым 2027 годом! ✨"); return
        self.ny_banner.setText("✨ С наступающим Новым 2027 годом! ✨")
        d = ny - now; self.ny_lbl.setText(f"🎄 До Нового года: {d.days} дн. {d.seconds // 3600} ч")

    def check_midnight(self):
        if self.cfg.get("ny2027_midnight_shown"): self.ny_chk.stop(); return
        if datetime.datetime.now() >= datetime.datetime(2027, 1, 1):
            self.ny_chk.stop(); self.ny_greeting(); self.update_ny()

    def ny_greeting(self):
        self.cfg["ny2027_midnight_shown"] = True; self.save_cfg()
        m = QMessageBox(self); m.setWindowTitle("С Новым годом! 🎄")
        m.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        m.setText("<h2 style='color:#FBBF24'>С Новым 2027 годом! 🎄✨</h2>"
                  "<p>Команда LunLauncher поздравляет вас!<br>"
                  "Желаем крутых сборок, лёгких побед на серверах и отличных каникул! 🎁</p>")
        m.setStandardButtons(QMessageBox.StandardButton.Ok)
        self._ny_box = m; m.show(); m.raise_(); m.activateWindow()
        if self.isMinimized(): self.showNormal()
        if not self.snow.isVisible(): self.snow.start(); self.garland.start()

    def status(self, t): self.stat.setText(t)

    def check_net(self):
        if self._net_checking: return
        self._net_checking = True
        threading.Thread(target=self._check_net_worker, daemon=True).start()

    def _check_net_worker(self):
        ok = online()
        self._net_checking = False
        self.sig_net.emit(ok)

    def _on_net_result(self, ok):
        if ok:
            self.net.setText("Подключение к интернету присутствует")
            self.net.setStyleSheet("color:#10B981;") 
            self.dot.setStyleSheet("color:#10B981")
        else:
            self.net.setText("Нет подключения к интернету")
            self.net.setStyleSheet("color:#EF4444;") 
            self.dot.setStyleSheet("color:#EF4444")

    def page(self, title, sub):
        w = QWidget(); l = QVBoxLayout(w); l.setContentsMargins(28, 24, 28, 24); l.setSpacing(4)
        l.addWidget(label(title, "h2")); l.addWidget(label(sub, "sub")); l.addSpacing(14)
        return w, l

    def glass(self):
        f = QFrame(); f.setObjectName("glass"); return f

    def page_account(self):
        w, l = self.page("Аккаунты", "Добавляйте несколько аккаунтов и переключайтесь между ними")
        g = self.glass(); v = QVBoxLayout(g); v.setContentsMargins(18, 16, 18, 16); v.setSpacing(10)
        v.addWidget(label("Ваши аккаунты", "lab"))
        sc = QScrollArea(); sc.setWidgetResizable(True); sc.setFrameShape(QFrame.Shape.NoFrame)
        sc.setMinimumHeight(150)
        inner = QWidget(); inner.setStyleSheet("background:transparent;")
        self.acc_box = QVBoxLayout(inner); self.acc_box.setContentsMargins(0, 0, 4, 0); self.acc_box.setSpacing(8)
        sc.setWidget(inner); v.addWidget(sc, 1)
        l.addWidget(g, 1)

        g2 = self.glass(); v2 = QVBoxLayout(g2); v2.setContentsMargins(18, 16, 18, 16); v2.setSpacing(10)
        v2.addWidget(label("Добавить аккаунт", "lab"))
        r = QHBoxLayout(); r.setSpacing(10)
        self.nick = QLineEdit(); self.nick.setPlaceholderText("Ник (3–16 символов)")
        self.nick.setMaxLength(16); self.nick.returnPressed.connect(self.add_offline)
        self.login_b = GBtn("Добавить", "ghost"); self.login_b.clicked.connect(self.add_offline)
        r.addWidget(self.nick, 1); r.addWidget(self.login_b); v2.addLayout(r)
        self.err = label("", "err"); v2.addWidget(self.err)
        l.addWidget(g2)
        return w

    def avatar(self, s):
        a = QFrame(); a.setObjectName("avatar"); a.setFixedSize(s, s)
        a.setStyleSheet(f"#avatar{{border-radius:{s // 2}px}}")
        l = QHBoxLayout(a); l.setContentsMargins(0, 0, 0, 0)
        l.addWidget(Moon(s // 2), 0, Qt.AlignmentFlag.AlignCenter); return a

    def _rebuild_accounts(self):
        while self.acc_box.count():
            it = self.acc_box.takeAt(0)
            if it.widget(): it.widget().deleteLater()
        if not self.accounts:
            self.acc_box.addWidget(label("Пока нет аккаунтов — добавьте ниже.", "sub"))
        for i, a in enumerate(self.accounts):
            is_act = (i == self.active)
            row = QFrame(); row.setObjectName("accrow")
            row.setStyleSheet("#accrow{background:#0A1A12;border-radius:12px;border:%s;}" %
                              ("2px solid #FBBF24" if is_act else "1px solid rgba(251,191,36,71)"))
            h = QHBoxLayout(row); h.setContentsMargins(12, 10, 12, 10); h.setSpacing(12)
            h.addWidget(self.avatar(40))
            c = QVBoxLayout(); c.setSpacing(0)
            n = QLabel(a["name"]); n.setStyleSheet("font-size:15px;font-weight:700;")
            c.addWidget(n); c.addWidget(label("Офлайн", "sub"))
            h.addLayout(c); h.addStretch()
            sel = GBtn("✓ Активен" if is_act else "Выбрать", "ghost"); sel.setEnabled(not is_act)
            sel.clicked.connect(lambda _=False, i=i: self.select_account(i))
            rm = GBtn("✕", "ghost"); rm.setToolTip("Удалить аккаунт")
            rm.clicked.connect(lambda _=False, i=i: self.delete_account(i))
            h.addWidget(sel); h.addWidget(rm)
            self.acc_box.addWidget(row)
        self.acc_box.addStretch()

    def _save_accounts(self):
        self.cfg["accounts"] = self.accounts; self.cfg["active"] = self.active
        self.save_cfg()

    def refresh_user(self):
        a = self.accounts[self.active] if self.active is not None else None
        self.user = a["name"] if a else None
        self._rebuild_accounts(); self._sync_acc_combo()

    def select_account(self, i):
        if not (0 <= i < len(self.accounts)): return
        self.active = i; self._save_accounts(); self.refresh_user()
        self.status(f"Активный аккаунт: {self.user}")
        if self.rpc.connected: self.rpc.update_state("В лаунчере", f"Аккаунт: {self.user}")

    def delete_account(self, i):
        if not (0 <= i < len(self.accounts)): return
        name = self.accounts[i]["name"]
        if QMessageBox.question(self, "Удалить аккаунт", f"Удалить аккаунт {name} из лаунчера?") != QMessageBox.StandardButton.Yes:
            return
        del self.accounts[i]
        if self.active is not None:
            if self.active == i: self.active = 0 if self.accounts else None
            elif self.active > i: self.active -= 1
        self._save_accounts(); self.refresh_user(); self.status("Аккаунт удалён")

    def add_offline(self):
        v = self.nick.text().strip()
        if not (3 <= len(v) <= 16 and v.replace("_", "").isalnum() and v.isascii()):
            self.err.setText("Ник: 3–16 символов, латиница, цифры или _"); return
        self.err.setText("")
        for k, a in enumerate(self.accounts):
            if a.get("type") == "offline" and a["name"].lower() == v.lower():
                self.nick.clear(); self.select_account(k); return
        self.accounts.append({"type": "offline", "name": v}); self.active = len(self.accounts) - 1
        self.nick.clear(); self._save_accounts(); self.refresh_user()
        self.status(f"Добро пожаловать, {v}!")
        if self.rpc.connected: self.rpc.update_state("В лаунчере", f"Аккаунт: {v}")

    def page_builds(self):
        w = QWidget(); l = QVBoxLayout(w); l.setContentsMargins(28, 24, 28, 24); l.setSpacing(4)

        header = QHBoxLayout()
        header.addWidget(label("Сборки", "h2")); header.addStretch()
        add_b = GBtn("+ Создать сборку", "ghost"); add_b.clicked.connect(self.create_build)
        header.addWidget(add_b)
        l.addLayout(header)
        l.addWidget(label("Выберите сборку и запускайте игру", "sub"))
        l.addSpacing(14)

        row = QHBoxLayout(); row.setSpacing(18)

        self.grid_widget = QWidget()
        self.grid = QGridLayout(self.grid_widget)
        self.grid.setSpacing(14); self.grid.setContentsMargins(4, 4, 4, 4)
        self.cards = []
        for i, b in enumerate(self.builds):
            is_custom = i >= len(DEFAULT_BUILDS)
            c = Card(i, b, self.pick, self.delete_build if is_custom else None, self.open_mods_by_idx, self.edit_build, self.clean_mods_by_idx)
            self.cards.append(c); self.grid.addWidget(c, i // 3, i % 3)

        scroll = QScrollArea(); scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame); scroll.setWidget(self.grid_widget)
        scroll.setStyleSheet("QScrollArea{background:transparent;border:0;}")
        self.grid_widget.setStyleSheet("background:transparent;")
        row.addWidget(scroll, 1)

        l.addLayout(row, 1)
        return w

    def _rebuild_builds(self):
        for c in self.cards:
            self.grid.removeWidget(c); c.deleteLater()
        self.cards = []
        for i, b in enumerate(self.builds):
            is_custom = i >= len(DEFAULT_BUILDS)
            c = Card(i, b, self.pick, self.delete_build if is_custom else None, self.open_mods_by_idx, self.edit_build, self.clean_mods_by_idx)
            self.cards.append(c); self.grid.addWidget(c, i // 3, i % 3)
        if hasattr(self, "build_combo"): self._fill_build_combo()

    def pick(self, i):
        if self.busy: return
        if not (0 <= i < len(self.builds)): return
        self.sel = i
        for k, c in enumerate(self.cards): c.set_sel(k == i)
        b = self.builds[i]
        if hasattr(self, "build_combo") and self.build_combo.currentIndex() != i:
            self.build_combo.setCurrentIndex(i)

        if b.get('mods_url') and not b.get('auto_mods'):
            self.dl_mods_btn.show()
        else:
            self.dl_mods_btn.hide()

    def create_build(self):
        if self.busy: return
        dlg = BuildDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted: return
        data = dlg.result_data()
        if any(b["name"].casefold() == data["name"].casefold() for b in self.builds):
            QMessageBox.warning(self, "Ошибка", "Сборка с таким названием уже существует."); return
        data["instance_name"] = data["name"]
        if any(instance_dir(".", b).name.casefold() == instance_dir(".", data).name.casefold() for b in self.builds):
            data["instance_name"] = data["name"] + "-" + uuid.uuid4().hex[:8]
        custom = self.cfg.setdefault("custom_builds", [])
        custom.append(data)
        self.save_cfg()
        self.builds = self._all_builds(); self._rebuild_builds()
        self.pick(len(self.builds) - 1)
        self.status(f"Сборка «{data['name']}» создана")

    def edit_build(self, i):
        if self.busy or self.running:
            QMessageBox.information(self, "Сборки", "Закройте игру перед изменением сборки."); return
        if not 0 <= i < len(self.builds): return
        old = self.builds[i]
        dlg = EditBuildDialog(self, old)
        if dlg.exec() != QDialog.DialogCode.Accepted: return
        name = dlg.name.text().strip()
        if any(j != i and b["name"].casefold() == name.casefold() for j, b in enumerate(self.builds)):
            QMessageBox.warning(self, "Ошибка", "Сборка с таким названием уже существует."); return
        patch = {"name": name, "instance_name": old.get("instance_name", old["name"]),
                 "loader_version": dlg.loader_version.text().strip() or None}
        if i < len(DEFAULT_BUILDS):
            self.cfg.setdefault("default_build_overrides", {})[str(i)] = patch
        else:
            self.cfg["custom_builds"][i - len(DEFAULT_BUILDS)] = dict(old, **patch)
        self.save_cfg(); self.builds = self._all_builds(); self._rebuild_builds(); self.pick(i)
        home = self.stack.widget(0); self.stack.removeWidget(home); home.deleteLater()
        self.stack.insertWidget(0, self.page_home()); self.go(1)
        self.status(f"Сборка «{name}» изменена")

    def delete_build(self, i):
        if self.busy: return
        if i < len(DEFAULT_BUILDS): return
        name = self.builds[i]['name']
        r = QMessageBox.question(self, "Удалить?", f"Удалить сборку «{name}»?",
                                 QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if r != QMessageBox.StandardButton.Yes: return
        idx = i - len(DEFAULT_BUILDS)
        if 0 <= idx < len(self.cfg.get("custom_builds", [])):
            del self.cfg["custom_builds"][idx]; self.save_cfg()
        self.builds = self._all_builds(); self._rebuild_builds()
        if self.sel >= len(self.builds): self.sel = 0
        self.pick(self.sel)
        self.status(f"Сборка «{name}» удалена")

    def open_mods_by_idx(self, i):
        game_dir = self.dir.text().strip() or str(Path.home() / ".lunlauncher" / "game")
        mods_dir = instance_dir(game_dir, self.builds[i]) / "mods"
        mods_dir.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32": os.startfile(mods_dir)
        elif sys.platform == "darwin": subprocess.Popen(["open", mods_dir])
        else: subprocess.Popen(["xdg-open", mods_dir])

    def open_mods(self):
        self.open_mods_by_idx(self.sel)

    def open_launcher_dir(self):
        """Иконка папки внизу: открывает папку лаунчера (игровая папка со всеми сборками), а не моды."""
        d = Path(self.dir.text().strip() or str(Path.home() / ".lunlauncher" / "game"))
        d.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32": os.startfile(d)
        elif sys.platform == "darwin": subprocess.Popen(["open", str(d)])
        else: subprocess.Popen(["xdg-open", str(d)])

    def download_mods(self):
        b = self.builds[self.sel]
        url = b.get('mods_url')
        if not url: return
        webbrowser.open(url)
        QMessageBox.information(self, "Скачивание модов", 
            "Открыт браузер со ссылкой на моды.\n\n"
            "Скачайте архив и распакуйте файлы .jar в папку 'mods' этой сборки.\n"
            "Открыть папку можно кнопкой '📁 Открыть моды'.")

    def clean_mods(self):
        self.clean_mods_by_idx(self.sel)

    def clean_mods_by_idx(self, i):
        if self.busy or self.running:
            QMessageBox.warning(self, "Сброс модов", "Закройте игру и дождитесь завершения установки."); return
        if not 0 <= i < len(self.builds): return
        b = self.builds[i]
        game_dir = self.dir.text().strip() or str(Path.home() / ".lunlauncher" / "game")
        mods_dir = instance_dir(game_dir, b) / "mods"
        after = "При следующем запуске моды будут установлены автоматически." if b.get("auto_mods") else "Моды автоматически восстановлены не будут."
        r = QMessageBox.question(self, "Сброс модов", f"Удалить все моды сборки «{b['name']}»?\n\nМиры и настройки сохранятся.\n{after}", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if r != QMessageBox.StandardButton.Yes: return
        try:
            if mods_dir.exists(): shutil.rmtree(mods_dir)
            mods_dir.mkdir(parents=True, exist_ok=True)
            self.status("Моды сброшены")
            QMessageBox.information(self, "Готово", after)
        except Exception as e:
            QMessageBox.warning(self, "Ошибка очистки", str(e))

    # ---- Ручные кнопки: оптимизация / сервер ----
    def _on_warn(self, title, text):
        QMessageBox.warning(self, title, text)

    def _run_async(self, status_text, fn):
        if self.busy: return
        self.status(status_text)
        def worker():
            try:
                fn()
                time.sleep(5)
                self.sig_status.emit("Готов к запуску")
            except Exception as e:
                record_error(traceback.format_exc()); traceback.print_exc()
                self.sig_status.emit(f"Ошибка: {e}")
        threading.Thread(target=worker, daemon=True).start()

    def manual_install_optimization(self):
        b = self.builds[self.sel]
        game_dir = self.dir.text().strip() or str(Path.home() / ".lunlauncher" / "game")
        inst_dir = instance_dir(game_dir, b); inst_dir.mkdir(parents=True, exist_ok=True)
        
        if has_optifine(inst_dir / "mods"):
            self.sig_warn.emit("Конфликт модов", "В этой сборке уже установлен OptiFine.\nОн выполняет роль оптимизации.\n\nЕсли хотите поставить Embeddium/Sodium, сначала удалите OptiFine из папки mods.")
            return
            
        loader, version = b.get("loader", "vanilla"), b["version"]
        self._run_async("Установка оптимизации...",
                        lambda: self._apply_optimization(inst_dir, loader, version,
                                                         lambda s: self.sig_status.emit(s)))

    def manual_add_server(self):
        b = self.builds[self.sel]
        game_dir = self.dir.text().strip() or str(Path.home() / ".lunlauncher" / "game")
        inst_dir = instance_dir(game_dir, b); inst_dir.mkdir(parents=True, exist_ok=True)
        
        default_ip = ""
        default_name = ""
        if b.get("auto_server"):
            default_ip = b["auto_server"]["ip"]
            default_name = b["auto_server"]["name"]
            
        dlg = AddServerDialog(self, default_ip, default_name)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            data = dlg.result_data()
            try:
                self._setup_server(inst_dir, data, force=True)
                self.status(f"Сервер {data['name']} ({data['ip']}) добавлен")
            except Exception as e:
                self.status(f"Ошибка: {e}")

    # ---- Сервер / оптимизация ----
    def _setup_server(self, inst_dir, server_info, force=False):
        """Добавляет сервер в servers.dat. При force=True перезаписывает."""
        servers_path = Path(inst_dir) / "servers.dat"
        server_ip = server_info["ip"]
        server_name = server_info["name"]

        try:
            if servers_path.exists() and not force:
                data = servers_path.read_bytes()
                if server_ip.encode("utf-8") in data:
                    print(f"[Server] Уже в списке: {server_ip}")
                    return
                if len(data) < 100:
                    servers_path.write_bytes(make_servers_dat(server_name, server_ip))
                    print(f"[Server] Перезаписан пустой servers.dat → {server_ip}")
                    return
                print(f"[Server] servers.dat не пуст. Удали {servers_path} чтобы добавить {server_ip}")
                return
            servers_path.write_bytes(make_servers_dat(server_name, server_ip))
            print(f"[Server] Создан/перезаписан servers.dat → {server_ip}")
        except Exception as e:
            print(f"[Server] Ошибка: {e}")
            record_error(traceback.format_exc()); traceback.print_exc()

    def _cleanup_mods(self, inst_dir, slugs):
        """Удаляет моды и их маркеры."""
        mods_dir = Path(inst_dir) / "mods"
        if not mods_dir.exists(): return
        for slug in slugs:
            for f in mods_dir.glob(f"{slug}*.jar"):
                try: f.unlink()
                except Exception: pass
            marker = mods_dir / f".{slug}.installed"
            if marker.exists():
                try: marker.unlink()
                except Exception: pass

    def _resolve_conflicts(self, inst_dir, setStatus):
        """Если найден OptiFine, удаляет конфликтующие моды, чтобы игра не вылетала."""
        mods_dir = Path(inst_dir) / "mods"
        if not has_optifine(mods_dir): return
        
        # Расширенный список конфликтов
        conflicts = ["embeddium", "oculus", "sodium", "iris", "rubidium", "magnesium"]
        deleted_any = False
        for f in list(mods_dir.glob("*.jar")):
            if any(c in f.name.lower() for c in conflicts):
                try:
                    f.unlink()
                    deleted_any = True
                    print(f"[Conflict] Удален мод: {f.name}")
                    # Удаляем маркер, чтобы он не мешал
                    marker = mods_dir / f".{f.stem.split('-')[0]}.installed"
                    if marker.exists(): marker.unlink()
                except Exception as e:
                    print(f"[Conflict] Ошибка удаления {f.name}: {e}")
        
        if deleted_any:
            setStatus("Удалены конфликтующие с OptiFine моды!")

    def _apply_optimization(self, inst_dir, loader, game_version, setStatus):
        """Моды для повышения FPS + быстрая графика (options.txt)."""
        mods_dir = Path(inst_dir) / "mods"
        mods_dir.mkdir(parents=True, exist_ok=True)

        if has_optifine(mods_dir):
            setStatus("Отмена: найден OptiFine")
            return

        opts_path = Path(inst_dir) / "options.txt"
        if not opts_path.exists():
            setStatus("Настройка графики для слабого ПК…")
            opts = ["graphicsMode:0", "renderDistance:6", "simulationDistance:5",
                    "particles:2", "ao:false", "entityShadows:false",
                    "clouds:false", "biomeBlendRadius:1", "mipmapLevels:0",
                    "maxFps:120", "enableVsync:false", "fov:0.0"]
            try:
                opts_path.write_text("\n".join(opts)); print("[Options] OK")
            except Exception as e:
                print(f"[Options] {e}")

        if loader == "fabric":
            perf = ["sodium", "lithium", "krypton", "ferrite-core", "immediatelyfast"]
        elif loader == "neoforge":
            perf = ["sodium", "lithium", "ferrite-core", "immediatelyfast"]
        elif loader == "forge":
            perf = ["embeddium", "canary", "ferrite-core", "clumps"]
        else:
            setStatus("Оптимизация: нужен Fabric, Forge или NeoForge"); return

        installed, failed = [], []
        for slug in perf:
            setStatus(f"Оптимизация: {slug}…")
            ok, err = modrinth_install(slug, game_version, loader, mods_dir, setStatus)
            if ok:
                installed.append(slug)
            else:
                failed.append(f"{slug} ({err})")
            time.sleep(0.5) # Защита от бана API

        msg = f"Оптимизация: {len(installed)}/{len(perf)} установлено"
        if failed: msg += f" · ошибки: {', '.join(failed)}"
        setStatus(msg)
        print(f"[Optimize] OK={installed} FAIL={failed}")

    def play(self):
        if self.busy: return
        if self.active is None or not self.accounts:
            self.go(2); self.status("Сначала добавьте аккаунт"); return
        if self.sel >= len(self.builds): return
        
        self.busy = True
        self._bar_max = 100
        self.bar.setRange(0, 100); self.bar.setValue(0); self.bar.show()
        self.play_b.setEnabled(False); self.acc_combo.setEnabled(False); self.build_combo.setEnabled(False)
        self.status("Запуск...")
        
        b = self.builds[self.sel]
        if self.rpc.connected:
            self.rpc.update_state(f"Запускает Minecraft", f"Сборка: {b['name']}")

        game_dir = self.dir.text().strip() or str(Path.home() / ".lunlauncher" / "game")
        ram = self.ram.value()

        threading.Thread(target=self._worker, args=(dict(self.accounts[self.active]), b, game_dir, ram), daemon=True).start()

    def _auto_install_mods(self, url, inst_dir, setStatus, setProgress, setMax):
        mods_dir = Path(inst_dir) / "mods"
        mods_dir.mkdir(parents=True, exist_ok=True)
        marker = mods_dir / ".auto_mods_installed"

        if marker.exists():
            return True 

        setStatus("Скачивание модов для сборки...")
        zip_path = Path(inst_dir) / "temp_mods.zip"

        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req) as response, open(zip_path, 'wb') as out_file:
                total_size = int(response.info().get('Content-Length', 0))
                downloaded = 0
                block_size = 8192
                if total_size > 0:
                    setMax(total_size)
                
                while True:
                    chunk = response.read(block_size)
                    if not chunk: break
                    out_file.write(chunk)
                    downloaded += len(chunk)
                    setProgress(downloaded)

            setStatus("Распаковка модов...")
            with zipfile.ZipFile(zip_path, 'r') as zip_ref:
                for file in zip_ref.namelist():
                    if file.endswith('.jar'):
                        filename = os.path.basename(file)
                        source = zip_ref.open(file)
                        target = open(mods_dir / filename, "wb")
                        with source, target:
                            shutil.copyfileobj(source, target)
            
            marker.touch() 
            setStatus("Моды успешно установлены!")
            return True
        except Exception as e:
            setStatus(f"Ошибка авто-установки модов: {e}")
            record_error(traceback.format_exc()); traceback.print_exc()
            return False
        finally:
            if zip_path.exists():
                zip_path.unlink()

    def _worker(self, acc, build, game_dir, ram):
        restore_network = None
        try:
            import minecraft_launcher_lib as mll
        except ImportError:
            self.sig_done.emit(False, "Установите: pip install minecraft-launcher-lib"); return
        try:
            Path(game_dir).mkdir(parents=True, exist_ok=True)
            inst_dir = instance_dir(game_dir, build)
            (inst_dir / "mods").mkdir(parents=True, exist_ok=True)

            def setStatus(s): logger.info(redact(s)); self.sig_status.emit(s)
            def setProgress(p): self.sig_progress.emit(int(p), -1)
            def setMax(m): self.sig_progress.emit(0, int(m))
            cb = {"setStatus": setStatus, "setProgress": setProgress, "setMax": setMax}
            restore_network = install_network_policy(game_dir, setStatus)

            def get_ids():
                return [v['id'] if isinstance(v, dict) else v for v in mll.utils.get_installed_versions(game_dir)]

            version = build['version']
            loader = build.get('loader', 'vanilla')
            req_loader_ver = build.get('loader_version')

            installed = get_ids()
            if version not in installed:
                self.sig_status.emit(f"Установка Minecraft {version}...")
                mll.install.install_minecraft_version(version, game_dir, callback=cb)
                installed = get_ids()
                
            java_exe = resolve_java(mll, game_dir, version, cb, self.cfg.get("java_mode", "Автоматически"))
            target_version = version

            if loader != "vanilla":
                if not hasattr(mll, "mod_loader"):
                    raise RuntimeError("Обновите библиотеку: pip install -U minecraft-launcher-lib")
                mod_loader = mll.mod_loader.get_mod_loader(loader)
                req_loader_ver = req_loader_ver or mod_loader.get_latest_loader_version(version)
                target_version = mod_loader.get_installed_version(version, req_loader_ver)
                if target_version not in installed or (loader == "neoforge" and not (Path(game_dir) / "versions" / target_version / ".lun_neoforge_repaired_v1").exists()):
                    setStatus(f"Установка {loader} {req_loader_ver}...")
                    target_version = mod_loader.install(version, game_dir, loader_version=req_loader_ver, callback=cb, java=java_exe)
                    if loader == "neoforge":
                        (Path(game_dir) / "versions" / target_version / ".lun_neoforge_repaired_v1").touch()

            if loader == "forge":
                target_version = ensure_forge_outputs(mll, mod_loader, game_dir, version, req_loader_ver, target_version, java_exe, cb)

            if build.get("auto_mods") and build.get("mods_url"):
                self._auto_install_mods(build["mods_url"], inst_dir, setStatus, setProgress, setMax)

            # Авто-сервер (LunCraft Beta)
            if build.get("auto_server"):
                self._setup_server(inst_dir, build["auto_server"])

            # Умная очистка конфликтов (если есть OptiFine, удаляем Embeddium/Oculus)
            self._resolve_conflicts(inst_dir, setStatus)

            # Оптимизация под слабый ПК
            if build.get("auto_mods") and self.cfg.get("optimize") and not has_optifine(inst_dir / "mods"):
                self._apply_optimization(inst_dir, loader, version, setStatus)

            user = acc["name"]; uid = offline_uuid(user); token = "0"  # Offline placeholder, not a Microsoft session

            opts = {
                "executablePath": java_exe,
                "username": user,
                "uuid": uid,
                "token": token,
                "gameDirectory": str(inst_dir),
                "jvmArguments": [f"-Xmx{ram}M", f"-Xms{max(512, ram // 2)}M"],
            }
            # Перепроверяем библиотеки и заново формируем команду из метаданных.
            for attempt in range(2):
                try:
                    repair_libraries(game_dir, target_version, setStatus)
                    if loader == "forge":
                        target_version = ensure_forge_outputs(mll, mod_loader, game_dir, version, req_loader_ver, target_version, java_exe, cb)
                    cmd = mll.command.get_minecraft_command(target_version, game_dir, opts)
                    cmd = fix_inherited_jar(cmd, game_dir, target_version)
                    validate_launch_paths(cmd)
                    break
                except DownloadError:
                    raise
                except Exception:
                    if attempt: raise
                    setStatus("Восстановление ядра и загрузчика...")
                    mll.install.install_minecraft_version(version, game_dir, callback=cb)
                    if loader != "vanilla":
                        target_version = mod_loader.install(version, game_dir, loader_version=req_loader_ver, callback=cb, java=java_exe)

            # Authlib 2.1.28 supports custom hosts, not the named "local" environment.
            # Only local profiles on 1.16.5 use the built-in offline fallback.
            if acc.get("type", "offline") == "offline" and version == "1.16.5":
                if "--userType" in cmd:
                    idx = cmd.index("--userType")
                    if idx + 1 < len(cmd):
                        cmd[idx + 1] = "legacy"
                cmd[1:1] = [
                    "-Dminecraft.api.auth.host=https://authserver.mojang.com",
                    "-Dminecraft.api.account.host=https://api.mojang.com",
                    "-Dminecraft.api.session.host=https://sessionserver.mojang.com",
                    "-Dminecraft.api.services.host=http://127.0.0.1:0",
                ]

            self.sig_status.emit("Запуск игры...")
            
            # Скрываем чёрное окно консоли при запуске Java на Windows
            flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            log_path = LOG_DIR / ("game-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6] + ".log")

            # Диагностика сохраняется независимо от расположения лаунчера.
            diagnostic = Path.home() / ".lunlauncher" / "launch_diagnostics.txt"
            safe_cmd = list(cmd)
            for i, arg in enumerate(cmd):
                if arg.lower() in ("--accesstoken", "--clienttoken", "--session", "--uuid", "--xuid", "--username") and i + 1 < len(cmd):
                    safe_cmd[i + 1] = "[hidden]"
            diagnostic.parent.mkdir(parents=True, exist_ok=True)
            diagnostic.write_text(
                f"LunLauncher {VERSION}\nMinecraft: {version}\nLoader: {loader}\nTarget: {target_version}\n"
                f"Account type: {acc.get('type', 'offline')}\n"
                f"Game log: {log_path}\n"
                + "Arguments (one per line):\n" + "\n".join(safe_cmd) + "\n",
                encoding="utf-8")
            with open(log_path, "w", encoding="utf-8", errors="replace") as log_file:
                start_time = time.time()
                proc = subprocess.Popen(cmd, cwd=str(inst_dir), stdout=log_file, stderr=subprocess.STDOUT, creationflags=flags)

                self.sig_done.emit(True, "Игра запущена")

                proc.wait()
                rc = proc.returncode
                elapsed = time.time() - start_time
                self.sig_closed.emit()

                # Если игра вылетела в первые 30 секунд
                if rc != 0:
                    crash_text = f"Код выхода: {rc}\n"
                    crash_text += explain_exit(rc, log_path.read_text(encoding="utf-8", errors="replace")) + "\n\n"
                    
                    # Ищем crash-report
                    crash_dir = inst_dir / "crash-reports"
                    newest_report = None
                    if crash_dir.exists():
                        reports = sorted(crash_dir.glob("crash-*.txt"), key=os.path.getmtime, reverse=True)
                        if reports:
                            newest_report = reports[0]
                    
                    # Проверяем, был ли краш-репорт создан только что (в течение последних 2 минут)
                    if newest_report and (newest_report.stat().st_mtime >= start_time):
                        with open(newest_report, "r", encoding="utf-8", errors="replace") as f:
                            lines = f.readlines()
                            crash_text += "Фрагмент краш-репорта:\n" + "".join(lines[:15])
                    else:
                        # Иначе читаем лог лаунчера (значит, вылет до генерации краша)
                        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                            lines = f.readlines()
                            crash_text += "Лог запуска (ошибка Java или вылет):\n" + "".join(lines[-100:])
                        if loader == "neoforge" and any("installation is corrupted" in line.lower() for line in lines):
                            (Path(game_dir) / "versions" / target_version / ".lun_neoforge_repaired_v1").unlink(missing_ok=True)
                            crash_text = f"Код выхода: {rc}\nПовреждена установка NeoForge. При следующем запуске будет выполнена переустановка.\n\n" + "".join(lines[-100:])

                    record_error(crash_text)
                    self.sig_crash.emit(redact(crash_text))
        except Exception as e:
            record_error(traceback.format_exc()); traceback.print_exc()
            self.sig_done.emit(False, f"Ошибка: {e}")
            self.sig_install_error.emit(redact(traceback.format_exc()))
        finally:
            if restore_network: restore_network()

    def _on_install_error(self, text):
        msg = QMessageBox(self)
        msg.setIcon(QMessageBox.Icon.Critical)
        msg.setWindowTitle("Ошибка установки или запуска")
        msg.setText("Не удалось подготовить Minecraft. Полный журнал доступен в деталях.")
        msg.setDetailedText(text)
        copy = msg.addButton("Копировать лог", QMessageBox.ButtonRole.ActionRole)
        copy.clicked.connect(lambda: QApplication.clipboard().setText(text))
        msg.addButton(QMessageBox.StandardButton.Ok)
        msg.exec()

    def _on_progress(self, cur, mx):
        if mx >= 0:
            self._bar_max = max(mx, 1)
            self.bar.setRange(0, 100); self.bar.setValue(0)
        else:
            pct = int(cur * 100 / self._bar_max) if self._bar_max > 0 else 0
            self.bar.setValue(min(max(pct, 0), 100))

    def _play_text(self):
        return "ВОЙТИ В ИГРУ"

    def _refresh_counter(self):
        if self.running:
            self.cnt.setText(f"🎮 Окон игры: {self.running}"); self.cnt.show()
        else:
            self.cnt.hide()
        if not self.busy and self.play_b.isEnabled():
            self.play_b.setText(self._play_text())

    def _on_done(self, ok, msg):
        self.bar.setValue(100 if ok else 0)
        self.status(msg)
        self.play_b.setText("ИГРА ЗАПУЩЕНА" if ok else "ОШИБКА")
        if ok:
            self.running += 1
            self.cnt.setText(f"🎮 Окон игры: {self.running}"); self.cnt.show()
            if self.rpc.connected:
                b = self.builds[self.sel]
                extra = f" (окон: {self.running})" if self.running > 1 else ""
                self.rpc.update_state("Играет в Minecraft", f"Сборка: {b['name']}{extra}")
        QTimer.singleShot(3500, self.reset_play)

    def _on_game_closed(self):
        self.running = max(0, self.running - 1)
        if self.rpc.connected and self.running == 0:
            self.rpc.update_state("В лаунчере", "Выбирает сборку")
        self._refresh_counter()

    def _on_crash(self, text):
        self.busy = False
        self.play_b.setEnabled(True)
        self.play_b.setText("ОШИБКА")
        self.acc_combo.setEnabled(True); self.build_combo.setEnabled(True)
        self.bar.hide()
        self.status("Игра вылетела")

        msg = QMessageBox(self)
        msg.setIcon(QMessageBox.Icon.Critical)
        msg.setWindowTitle("Minecraft вылетел")
        msg.setText("Игра закрылась с ошибкой при запуске.")
        
        # Если в тексте есть Tesselator — выводим специальный совет
        if "installation is corrupted" in text.lower():
            advice = "NeoForge не прошёл проверку установки. Запустите сборку повторно для переустановки. Для Minecraft 1.21.11 требуется Java 21."
        elif "Tesselator" in text or "RenderSystem" in text:
            advice = "<b>Обнаружен конфликт модов рендеринга (OptiFine vs Oculus/Embeddium).</b><br><br>"
        elif "OutOfMemory" in text or "-805306369" in text:
            advice = "<b>Не хватает оперативной памяти.</b> Увеличьте ОЗУ в настройках лаунчера.<br><br>"
        else:
            advice = ""
            
        if "installation is corrupted" not in text.lower(): advice += ("Рекомендуется нажать кнопку <b>'🧹 Сбросить моды'</b> на главном экране, чтобы полностью очистить папку, "
                   "настройки и скачать сборку заново.<br><br>"
                   "Убедитесь, что в настройках выбрана <b>Java 17</b> (для 1.20.1).")

        msg.setInformativeText(advice)
        msg.setDetailedText(text)
        
        # Жесткая стилизация, чтобы текст в деталях был виден
        msg.setStyleSheet("""
            QMessageBox { background-color: #10261B; }
            QLabel { color: #fff; font-size: 14px; }
            QTextEdit { background-color: #0A1A12; color: #FFFFFF; border: 1px solid #E11D48; font-family: monospace; }
            QPushButton { background-color: #E11D48; color: #fff; border: 1px solid #FBBF24; border-radius: 6px; padding: 6px 16px; min-width: 70px; font-weight: bold; }
            QPushButton:hover { background-color: #FBBF24; }
            QMenu { background-color: #10261B; border: 1px solid #E11D48; }
            QMenu::item { color: #fff; padding: 4px 20px; }
            QMenu::item:selected { background-color: #E11D48; }
        """)
        msg.exec()

    def reset_play(self):
        self.busy = False; self.play_b.setEnabled(True)
        self.acc_combo.setEnabled(True); self.build_combo.setEnabled(True)
        self.play_b.setText(self._play_text()); self.bar.hide(); self.status("Готов к запуску")

    def page_settings(self):
        w, l = self.page("Настройки", "Память, Java и папка игры"); l.setSpacing(12)
        scroll = QScrollArea(); scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget(); inner.setStyleSheet("background:transparent;")
        l.addWidget(scroll, 1); scroll.setWidget(inner)
        l = QVBoxLayout(inner); l.setContentsMargins(0, 0, 12, 0); l.setSpacing(12)
        g = self.glass(); v = QVBoxLayout(g); v.setContentsMargins(22, 18, 22, 18)
        top = QHBoxLayout(); top.addWidget(label("Выделение ОЗУ", "lab")); top.addStretch()
        self.ram_v = label("4096 МБ", "val"); self.ram_v.setMinimumHeight(30); top.addWidget(self.ram_v); v.addLayout(top)
        total = total_ram_mb()
        self.max_ram = max(2048, min(16384, total // 512 * 512))
        self.ram = QSlider(Qt.Orientation.Horizontal)
        self.ram.setMinimumHeight(24)
        self.ram.setRange(1024, self.max_ram); self.ram.setSingleStep(512)
        self.ram.setValue(min(self.cfg.get("ram", 4096), self.max_ram))
        self.ram.valueChanged.connect(self.on_ram); v.addWidget(self.ram)
        r = QHBoxLayout()
        r.addWidget(label(f"Доступно: {total} МБ · максимум: {self.max_ram} МБ", "sub")); r.addStretch()
        auto = GBtn("Авто", "ghost")
        auto.setMinimumHeight(38)
        auto.clicked.connect(lambda: self.ram.setValue(self.max_ram // 2 // 512 * 512))
        r.addWidget(auto); v.addLayout(r); l.addWidget(g); self.on_ram(self.ram.value())

        two = QHBoxLayout(); two.setSpacing(14)
        g1 = self.glass(); a = QVBoxLayout(g1); a.setContentsMargins(18, 14, 18, 16)
        a.addWidget(label("Версия Java", "lab"))
        self.java = QComboBox(); sysj = shutil.which("java")
        self.java.addItems(["Автоматически", "Системная Java"])
        self.java.setCurrentText(self.cfg.get("java_mode", "Автоматически"))
        self.java.setMinimumHeight(46)
        self.java.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.java.setMinimumContentsLength(12)
        a.addWidget(self.java)
        g2 = self.glass(); b = QVBoxLayout(g2); b.setContentsMargins(18, 14, 18, 16)
        b.addWidget(label("Папка игры", "lab"))
        d = QHBoxLayout()
        self.dir = QLineEdit(self.cfg.get("dir", str(Path.home() / ".lunlauncher" / "game")))
        br = GBtn("…", "ghost"); br.setFixedWidth(46); br.clicked.connect(self.browse)
        self.dir.setMinimumHeight(46); br.setMinimumHeight(46)
        d.addWidget(self.dir, 1); d.addWidget(br); b.addLayout(d)
        two.addWidget(g1, 1); two.addWidget(g2, 1); l.addLayout(two)

        # ---- Производительность ----
        pg = self.glass(); pv = QVBoxLayout(pg)
        pv.setContentsMargins(18, 14, 18, 16)
        pv.addWidget(label("Производительность", "lab"))

        self.optimize_cb = QCheckBox("⚡ Оптимизация под слабый ПК (Sodium/Embeddium + быстрая графика)")
        self.optimize_cb.setChecked(self.cfg.get("optimize", False))
        self.optimize_cb.setToolTip(
            "Устанавливает моды для повышения FPS и снижает настройки графики.\n"
            "Рекомендуется 2048–4096 МБ ОЗУ для слабых ПК."
        )
        pv.addWidget(self.optimize_cb)

        l.addWidget(pg)
        self.theme_choice = QComboBox(); self.theme_choice.addItems(["Новогодняя", "Фиолетовая", "Тёмная", "Светлая"])
        self.theme_choice.setCurrentText(self.cfg.get("theme", "Новогодняя"))
        l.addWidget(label("Тема оформления", "lab")); l.addWidget(self.theme_choice)
        self.bg_path = QLineEdit(self.cfg.get("background", "")); self.bg_path.setReadOnly(True)
        bg = GBtn("Выбрать фон", "ghost"); bg.clicked.connect(self.choose_background)
        clear = GBtn("Убрать фон", "ghost"); clear.clicked.connect(self.bg_path.clear)
        l.addWidget(self.bg_path); l.addWidget(bg); l.addWidget(clear)
        self.ads_cb = QCheckBox("Показывать рекламу серверов на главной")
        self.ads_cb.setChecked(self.cfg.get("server_ads", True)); l.addWidget(self.ads_cb)
        logs = GBtn("Журнал ошибок и запуска", "ghost"); logs.clicked.connect(self.show_logs); l.addWidget(logs)
        update_btn = GBtn("Проверить обновления", "ghost")
        update_btn.setMinimumHeight(44)
        update_btn.clicked.connect(lambda: self.check_updates(True))
        l.addWidget(update_btn)

        f = QHBoxLayout()
        self.rem = QCheckBox("Запоминать выбранный аккаунт"); self.rem.setChecked(self.cfg.get("remember", True))
        sv = GBtn("Сохранить настройки"); sv.clicked.connect(self.save_settings); sv.setMinimumHeight(44)
        self.snow_cb = QCheckBox("Снег и гирлянда 🎄"); self.snow_cb.setChecked(self.cfg.get("snow", True))
        f.addWidget(self.rem); f.addSpacing(16); f.addWidget(self.snow_cb); f.addStretch(); f.addWidget(sv)
        l.addLayout(f); l.addStretch()
        for widget in (g, g1, g2, pg):
            widget.setMinimumHeight(widget.sizeHint().height())
        inner.setMinimumHeight(l.minimumSize().height())
        return w

    def choose_background(self):
        p, _ = QFileDialog.getOpenFileName(self, "Фон", "", "Изображения (*.png *.jpg *.jpeg *.webp)")
        if p: self.bg_path.setText(p)

    def apply_theme(self):
        theme = self.cfg.get("theme", "Новогодняя")
        q = QSS
        palettes = {"Фиолетовая": ["#24183d", "#120c22", "#302044", "#38254d", "#1c142b"], "Тёмная": ["#22252a", "#111318", "#292d34", "#30353d", "#17191e"], "Светлая": ["#dce2ed", "#c5cddd", "#e8edf5", "#d2daea", "#f4f6fb"]}
        if theme in palettes:
            for old,new in zip(["#0D2418","#08140E","#10261B","#0E2F20","#0A1A12"],palettes[theme]): q=q.replace(old,new)
            if theme == "Светлая": q += "\n#root QLabel, #root QCheckBox, QLineEdit, QComboBox {color:#182033;}"
        QApplication.instance().setStyleSheet(q)
        root = self.findChild(QFrame,"root")
        path = self.cfg.get("background", "")
        if root:
            root.setStyleSheet(('#root {border-image:url("'+Path(path).as_posix().replace('"','%22')+'");}') if path and Path(path).is_file() else "")

    def show_logs(self):
        d = QDialog(self); d.setWindowTitle("Логи LunLauncher"); d.resize(850,550)
        layout = QVBoxLayout(d); combo = QComboBox(); view = QPlainTextEdit(); view.setReadOnly(True)
        files = sorted(LOG_DIR.glob("*.log*"), key=lambda p:p.stat().st_mtime, reverse=True)
        for p in files: combo.addItem(p.name, str(p))
        def load_log():
            p = combo.currentData()
            if p:
                with open(p,"rb") as f:
                    f.seek(max(0,Path(p).stat().st_size-2*1024*1024)); view.setPlainText(redact(f.read().decode("utf-8","replace")))
        combo.currentIndexChanged.connect(load_log); layout.addWidget(combo); layout.addWidget(view); load_log()
        copy = GBtn("Копировать лог", "ghost"); copy.clicked.connect(lambda: QApplication.clipboard().setText(view.toPlainText())); layout.addWidget(copy)
        folder = GBtn("Папка логов", "ghost"); folder.clicked.connect(lambda: webbrowser.open(LOG_DIR.as_uri())); layout.addWidget(folder)
        export = GBtn("Сохранить лог", "ghost")
        def save():
            p,_ = QFileDialog.getSaveFileName(d,"Сохранить лог","launcher.log","Логи (*.log *.txt)")
            if p: Path(p).write_text(view.toPlainText(),encoding="utf-8")
        export.clicked.connect(save); layout.addWidget(export); d.exec()

    def on_ram(self, v):
        v = round(v / 512) * 512
        if v != self.ram.value(): self.ram.setValue(v); return
        self.ram_v.setText(f"{v} МБ")

    def browse(self):
        p = QFileDialog.getExistingDirectory(self, "Папка игры", self.dir.text())
        if p: self.dir.setText(p)

    def save_settings(self):
        old_optimize = self.cfg.get("optimize", False)
        
        self.cfg.update(
            ram=self.ram.value(), java_mode=self.java.currentText(), theme=self.theme_choice.currentText(), background=self.bg_path.text(), server_ads=self.ads_cb.isChecked(),
            dir=self.dir.text().strip(), remember=self.rem.isChecked(),
            optimize=self.optimize_cb.isChecked(), snow=self.snow_cb.isChecked(),
        )
        if self.snow_cb.isChecked(): self.snow.start(); self.garland.start()
        else: self.snow.stop(); self.garland.stop()
        self.cfg["active"] = self.active
        self.save_cfg()
        
        self.apply_theme(); self.server_ads.setVisible(self.cfg.get("server_ads", True))
        # Обновляем видимость кнопок на главном экране
        self.opt_now_btn.setVisible(self.cfg["optimize"])
        
        # Удаляем моды, если настройки были отключены
        b = self.builds[self.sel]
        game_dir = self.dir.text().strip() or str(Path.home() / ".lunlauncher" / "game")
        inst_dir = instance_dir(game_dir, b)
        
        if old_optimize and not self.cfg["optimize"]:
            self._cleanup_mods(inst_dir, ["sodium", "lithium", "krypton", "ferrite-core", "immediatelyfast", "embeddium", "canary", "clumps"])
            self.status("Оптимизация отключена. Моды удалены.")

        if not (old_optimize and not self.cfg["optimize"]):
            self.status("Настройки сохранены")
            
        QTimer.singleShot(2500, lambda: self.status("Готов к запуску") if not self.busy else None)

if __name__ == "__main__":
    app = QApplication(sys.argv); app.setStyleSheet(QSS)
    _ic = resource_path("icon.png")
    if _ic.exists(): app.setWindowIcon(QIcon(str(_ic)))
    w = Launcher(); w.show(); sys.exit(app.exec())
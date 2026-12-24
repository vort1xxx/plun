"""Private VLESS Reality transport for this bot; no system routes or global Xray changes."""
import argparse
import atexit
import base64
import getpass
import hashlib
import http.client
import io
import json
import os
import platform
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
SERVICE = "playerokuniversal"
XRAY_VERSION = "v26.11.9"
ASSETS = {
    "x86_64": ("Xray-linux-64.zip", "b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82"),
    "aarch64": (
        "Xray-linux-arm64-v8a.zip",
        "64ed6858982a7f5eb85d88b811089063bd4f17561f4c8f44e0f1dc8e6f6430be",
    ),
}


def parse_vless(value):
    # Accept a link copied with Markdown escaping, without changing its credentials.
    value = re.sub(r"\\([:./_?=&@#-])", r"\1", value.strip())
    try:
        uri = urlsplit(value)
        if uri.scheme != "vless" or not uri.hostname or uri.password or uri.path not in {"", "/"}:
            raise ValueError
        user_id = str(uuid.UUID(unquote(uri.username or "")))
        port = uri.port if uri.port is not None else 443
        if not 1 <= port <= 65535:
            raise ValueError
        query = parse_qs(uri.query, keep_blank_values=True)
        if any(len(items) != 1 for items in query.values()):
            raise ValueError
        args = {key: items[0] for key, items in query.items()}
        if args.get("type", "tcp") not in {"tcp", "raw"} or args.get("encryption", "none") != "none":
            raise ValueError
        if args.get("security") != "reality":
            raise ValueError
        public_key = args.get("pbk", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", public_key):
            raise ValueError
        if len(base64.urlsafe_b64decode(public_key + "=")) != 32:
            raise ValueError
        sid = args.get("sid", "")
        if not re.fullmatch(r"(?:[0-9a-fA-F]{2}){0,8}", sid):
            raise ValueError
        sni = args.get("sni", "")
        if not sni or any(char.isspace() or char in "/\\" for char in sni):
            raise ValueError
        fingerprint = args.get("fp", "chrome")
        if fingerprint not in {
            "chrome",
            "firefox",
            "safari",
            "ios",
            "android",
            "edge",
            "random",
            "randomized",
        }:
            raise ValueError
        flow = args.get("flow", "")
        if flow not in {"", "xtls-rprx-vision"}:
            raise ValueError
        return {
            "address": uri.hostname,
            "port": port,
            "id": user_id,
            "flow": flow,
            "serverName": sni,
            "fingerprint": fingerprint,
            "publicKey": public_key,
            "shortId": sid,
            "spiderX": args.get("spx", "/"),
        }
    except (ValueError, TypeError):
        raise ValueError(
            "Нужна VLESS Reality-ссылка с UUID, type=tcp, sni, pbk и sid. Ссылка в ошибке не выводится."
        ) from None


def xray_config(link, port, password):
    if not 1024 <= port <= 65535 or not password:
        raise ValueError("Для локального VPN нужен порт 1024–65535 и пароль прокси.")
    node = parse_vless(link)
    user = {"id": node["id"], "encryption": "none"}
    if node["flow"]:
        user["flow"] = node["flow"]
    return {
        "log": {"loglevel": "none"},
        "inbounds": [
            {
                "tag": "plun-local",
                "listen": "127.0.0.1",
                "port": port,
                "protocol": "http",
                "settings": {"accounts": [{"user": "plun", "pass": password}]},
            }
        ],
        "outbounds": [
            {
                "tag": "plun-vless",
                "protocol": "vless",
                "settings": {"vnext": [{"address": node["address"], "port": node["port"], "users": [user]}]},
                "streamSettings": {
                    "network": "tcp",
                    "security": "reality",
                    "realitySettings": {
                        name: node[name]
                        for name in ("serverName", "fingerprint", "publicKey", "shortId", "spiderX")
                    },
                },
            }
        ],
    }


def install_xray(base):
    name, expected = ASSETS.get(platform.machine(), (None, None))
    if not name:
        raise RuntimeError("Отдельный Xray для бота поддерживает Linux x86_64 и aarch64.")
    directory = base
    private_dir(directory)
    binary, stamp = directory / "plun-xray", directory / "plun-xray.version"
    if not binary.is_symlink() and not stamp.is_symlink() and binary.is_file() and stamp.is_file() and stamp.read_text().strip() == XRAY_VERSION:
        return binary
    print("[plun] Загружаю отдельный Xray для бота (существующий Xray не меняется)…", flush=True)
    try:
        with urlopen(
            f"https://github.com/XTLS/Xray-core/releases/download/{XRAY_VERSION}/{name}", timeout=45
        ) as response:
            archive = response.read(100_000_001)
        if len(archive) > 100_000_000 or hashlib.sha256(archive).hexdigest() != expected:
            raise RuntimeError("Контрольная сумма Xray не совпала; установка прекращена.")
        with zipfile.ZipFile(io.BytesIO(archive)) as package:
            content = package.read("xray")
        temporary = directory / "plun-xray.new"
        if any(path.is_symlink() for path in (binary, stamp, temporary)):
            raise RuntimeError("Файлы Xray не должны быть ссылками.")
        temporary.write_bytes(content)
        temporary.chmod(0o755)
        temporary.replace(binary)
        stamp.write_text(XRAY_VERSION + "\n")
    except RuntimeError:
        raise
    except Exception:
        raise RuntimeError("Не удалось загрузить отдельный Xray из официального GitHub-релиза.") from None
    return binary


PROXY_KEYS = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "no_proxy", "NO_PROXY")
_runtime = None
_previous_env = None


def private_dir(path):
    if path.is_symlink():
        raise RuntimeError("Каталог VLESS не должен быть символической ссылкой.")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def folder(root=ROOT):
    state = root / ".deploy"
    if state.is_symlink():
        raise RuntimeError("Каталог .deploy не должен быть символической ссылкой.")
    return state / "vless"


def link_path(root=ROOT):
    return folder(root) / "link.json"


def read_link(root=ROOT):
    path = link_path(root)
    if path.parent.is_symlink() or path.is_symlink():
        raise RuntimeError("Настройки VLESS не должны быть символической ссылкой.")
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))["link"]
        parse_vless(value)
        return value
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError("Настройки VLESS повреждены. Повторите настройку VLESS.") from None


def save_link(root, link):
    parse_vless(link)
    path = link_path(root)
    private_dir(path.parent)
    if path.is_symlink():
        raise RuntimeError("Настройки VLESS не должны быть символической ссылкой.")
    fd, tmp = tempfile.mkstemp(prefix=".link-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"link": link}, stream)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def terminate(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


class Tunnel:
    def __init__(self, base, link, binary):
        self.port = free_port()
        self.password = secrets.token_urlsafe(32)
        self.proxy = f"plun:{self.password}@127.0.0.1:{self.port}"
        self.process = None
        self.directory = tempfile.TemporaryDirectory(prefix="session-", dir=private_dir(base))
        path = Path(self.directory.name) / "client.json"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(xray_config(link, self.port, self.password), stream)
            args = [str(binary), "run"]
            check = subprocess.run(args + ["-test", "-config", str(path)], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=20)
            if check.returncode:
                raise RuntimeError("Xray отклонил конфигурацию VLESS.")
            self.process = subprocess.Popen(args + ["-config", str(path)], stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(50):
                if self.process.poll() is not None:
                    raise RuntimeError("Xray завершился при запуске.")
                try:
                    # No credentials are sent externally by this local readiness probe.
                    with socket.create_connection(("127.0.0.1", self.port), timeout=.2):
                        break
                except OSError:
                    time.sleep(.1)
            else:
                raise RuntimeError("Локальный Xray не запустился.")
            path.unlink()  # Xray loaded the config; leave no extra plaintext copy.
        except BaseException:
            self.close()
            raise

    def check(self, host):
        # An unauthenticated HTTPS request with normal certificate verification;
        # never send the bot token, cookies, or any business request.
        auth = base64.b64encode(f"plun:{self.password}".encode()).decode()
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=12,
                                           context=ssl.create_default_context())
        conn.set_tunnel(host, 443, headers={"Proxy-Authorization": "Basic " + auth})
        try:
            conn.request("HEAD", "/")
            response = conn.getresponse()
            if not 100 <= response.status <= 599:
                raise RuntimeError("Некорректный ответ HTTPS.")
        except (OSError, http.client.HTTPException, ssl.SSLError):
            raise RuntimeError(f"Через VLESS не отвечает {host}.") from None
        finally:
            conn.close()

    def close(self):
        if self.process is not None:
            terminate(self.process)
        self.directory.cleanup()


def start_runtime(root=ROOT):
    global _runtime, _previous_env
    if _runtime is not None:
        if _runtime.process.poll() is not None:
            raise RuntimeError("Xray остановлен. Перезапустите plun.")
        return
    link = read_link(root)
    if link is None:
        return
    if platform.system() != "Linux":
        raise RuntimeError("Режим VLESS поддерживается на Linux VPS.")
    base = folder(root)
    binary = base / "plun-xray"
    if binary.is_symlink() or not binary.is_file() or not os.access(binary, os.X_OK):
        raise RuntimeError("Xray не установлен. Выполните настройку VLESS заново.")
    _runtime = Tunnel(base, link, binary)
    # Standard proxy-aware libraries used by optional modules inherit this
    # process-only environment. Explicit core proxy settings are also overridden.
    _previous_env = {name: os.environ.get(name) for name in PROXY_KEYS}
    for name in PROXY_KEYS:
        os.environ[name] = "" if name.lower() == "no_proxy" else "http://" + _runtime.proxy


def stop_runtime():
    global _runtime, _previous_env
    if _runtime is not None:
        try:
            _runtime.close()
        finally:
            _runtime = None
            for name, old in (_previous_env or {}).items():
                if old is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = old
            _previous_env = None


atexit.register(stop_runtime)


def effective_proxy(config, source):
    if _runtime is not None:
        # Keep returning the local endpoint even if Xray died, never fall back.
        return _runtime.proxy
    if read_link() is not None:
        raise RuntimeError("VLESS настроен, но Xray не запущен. Перезапустите plun.")
    return config[source]["api"]["proxy"] or None


def enabled():
    return _runtime is not None or read_link() is not None


def active_status():
    if _runtime is not None:
        return "VLESS Reality (Xray)" if _runtime.process.poll() is None else "VLESS: Xray остановлен"
    return "VLESS настроен, требуется запуск" if enabled() else "Обычное подключение / HTTP-прокси"


def systemctl(*args):
    result = subprocess.run(["systemctl", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
    if result.returncode:
        raise RuntimeError("Команда systemd не выполнена. Проверьте pluniversal status.")


def set_link(root, link):
    # The running bot and old link remain untouched until the candidate works.
    parse_vless(link)
    binary = install_xray(private_dir(folder(root)))
    candidate = Tunnel(folder(root), link, binary)
    try:
        for host in ("api.telegram.org", "playerok.com", "ws.playerok.com"):
            candidate.check(host)
            print(f"{host}: HTTPS доступен.", flush=True)
    finally:
        candidate.close()
    save_link(root, link)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Настройка VLESS Reality только для plun")
    parser.add_argument("action", choices=("set", "status", "off"), nargs="?", default="set")
    args = parser.parse_args(argv)
    try:
        if args.action == "status":
            print("VLESS настроен." if read_link(ROOT) else "VLESS выключен.")
            return 0
        if platform.system() != "Linux" or os.geteuid() != 0:
            raise RuntimeError("Запустите команду через sudo на Linux VPS.")
        # Serialize with the existing automatic update lock.
        from deploy import deployment_lock
        with deployment_lock(ROOT / ".deploy"):
            old = read_link()
            if args.action == "set":
                if not sys.stdin.isatty():
                    raise RuntimeError("Для скрытого ввода нужна интерактивная SSH-сессия.")
                link = getpass.getpass("Новая VLESS Reality ссылка (ввод скрыт): ").strip()
                if not link:
                    print("Отменено; настройки не менялись.")
                    return 0
                set_link(ROOT, link)
            else:
                if old is None:
                    print("VLESS уже выключен.")
                    return 0
                link_path(ROOT).unlink()
            try:
                systemctl("restart", SERVICE)
            except BaseException:
                if old is None:
                    link_path(ROOT).unlink(missing_ok=True)
                else:
                    save_link(ROOT, old)
                systemctl("restart", SERVICE)
                raise
        print("VLESS применён. Логи: pluniversal log" if args.action == "set" else "VLESS выключен; прежние HTTP-прокси сохранены.")
        return 0
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError, KeyboardInterrupt, EOFError):
        # Never echo the URI or raw subprocess output.
        error = sys.exc_info()[1]
        if isinstance(error, (RuntimeError, ValueError)):
            print(str(error), file=sys.stderr)
        else:
            print("Не удалось настроить VLESS; проверьте состояние бота и повторите команду.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

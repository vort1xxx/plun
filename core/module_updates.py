"""Optional per-module updates from owner-controlled GitHub repositories.

All actual file swaps run under deploy.py's existing deployment lock. Module
settings/data are never included in the replacement or rollback file list.
"""
import ast
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from uuid import uuid4
import zipfile


SOURCES = {
    "holdboost_module": "vort1xxx/plun-holdboost",
    "twofa_module": "vort1xxx/plun-twofa",
    "boost_price_feed": "vort1xxx/plun-boost-prices-module",
}
ROOT = Path(__file__).resolve().parents[1]
MAX_ARCHIVE = 50 * 1024 * 1024
MAX_EXPANDED = 100 * 1024 * 1024
MAX_FILES = 1000
SAFE_REPO = re.compile(r"vort1xxx/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
SAFE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}\Z")
SAFE_VERSION = re.compile(r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\Z")
SHA256 = re.compile(r"[a-f0-9]{64}\Z")
PROTECTED = {
    ".git", ".deploy", ".ssh", ".codex", ".agents", ".aws", ".venv", "venv",
    "bot_settings", "bot_data", "module_settings", "module_data", "logs", "__pycache__",
    "artifacts", "temp", "modules_off", "modules_clients", "modules_removed",
}


def is_protected(name):
    return any(p in PROTECTED or p.startswith(".env") or p.endswith(
        (".pem", ".key", ".token", ".pyc", ".pyo", ".log")) for p in PurePosixPath(name).parts)


def read(path, default=None):
    try:
        if path.is_symlink():
            return default
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else default
    except (OSError, ValueError):
        return default


def write(path, data):
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Небезопасный путь настроек обновления")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".module-update-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def module_dir(root, name, require_installed=True):
    if not isinstance(name, str) or not SAFE_NAME.fullmatch(name):
        return None
    modules = root / "modules"
    path = modules / name
    if modules.is_symlink() or path.is_symlink() or not path.is_dir():
        return None
    if require_installed and ((path / "__init__.py").is_symlink() or not (path / "__init__.py").is_file()):
        return None
    return path



def enabled_on_start(root, name):
    path = module_dir(root, name)
    if path is None or (path / "module_settings").is_symlink():
        return True
    return read(path / "module_settings" / "module_enabled.json", {}).get("enabled") is not False


def save_enabled(root, name, enabled):
    path = module_dir(root, name)
    if path is None:
        return
    if (path / "module_settings").is_symlink():
        raise ValueError("Небезопасный путь настроек модуля")
    write(path / "module_settings" / "module_enabled.json", {"enabled": bool(enabled)})

def source_for(root, name):
    path = module_dir(root, name)
    if path is None:
        return None
    if name in SOURCES:
        return SOURCES[name]
    marker = read(path / "module_update_source.json", {})
    repo = marker.get("repository")
    if (isinstance(repo, str) and SAFE_REPO.fullmatch(repo)
            and repo.casefold() not in ("vort1xxx/plun", "vort1xxx/boost-prices")
            and repo not in SOURCES.values()):
        return repo
    return None


def external_path(root, filename):
    parts = PurePosixPath(filename).parts
    return (len(parts) >= 3 and parts[0] == "modules"
            and (parts[1] in SOURCES or source_for(root, parts[1]) is not None))


def preference_path(root, name):
    path = module_dir(root, name)
    if path is None or (path / "module_settings").is_symlink():
        raise ValueError("Модуль не установлен")
    return path / "module_settings" / "module_update.json"


def preferences(root, name):
    try:
        result = read(preference_path(root, name), {})
    except ValueError:
        result = {}
    return {"enabled": result.get("enabled") is True,
            "request": result.get("request"), "action": result.get("action"), "repo": result.get("repo")}


def set_preference(root, name, action):
    if source_for(root, name) is None:
        raise ValueError("Для модуля не задан доверенный репозиторий")
    path = preference_path(root, name)
    value = preferences(root, name)
    value["repo"] = source_for(root, name)
    if action in ("on", "off"):
        value["enabled"] = action == "on"
        if action == "off":
            value.update(request=None, action=None)
    elif action in ("check", "install"):
        value.update(request=uuid4().hex, action=action)
    else:
        raise ValueError("Неизвестная команда")
    write(path, value)


def state_dir(root, name):
    # name is validated independently before any filesystem mutation.
    if not SAFE_NAME.fullmatch(name):
        raise ValueError("Недопустимый модуль")
    parent = root / ".deploy"
    target = parent / "module_updates" / name
    if parent.is_symlink() or target.parent.is_symlink() or target.is_symlink():
        raise ValueError("Небезопасный каталог обновлений")
    return target


def status(root, name):
    try:
        state = state_dir(root, name)
        installed = read(state / "current.json", {})
        result = read(state / "status.json", {})
        path = module_dir(root, name)
        if path is None:
            return {}
        if installed.get("identity") != identity(path):
            installed = {}
        return {"installed": installed.get("version"), "latest": result.get("latest"),
                "checked_at": result.get("checked_at"), "message": result.get("message")}
    except (ValueError, OSError):
        return {}


def identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


def version_tuple(version):
    if not isinstance(version, str) or not SAFE_VERSION.fullmatch(version):
        raise ValueError("Неизвестный формат версии модуля")
    return tuple(int(v) for v in version.split("."))


def validate_manifest(raw, name):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        raise ValueError("Некорректный manifest.json") from None
    if (not isinstance(value, dict) or type(value.get("schema")) is not int or value["schema"] != 1
            or value.get("module") != name or not isinstance(value.get("sha256"), str)
            or not SHA256.fullmatch(value["sha256"])):
        raise ValueError("Манифест не соответствует модулю")
    version_tuple(value.get("version"))
    return value


def read_blob(api, cache, commit, filename, limit):
    if filename not in ("manifest.json", "module.zip") or not re.fullmatch(r"[a-f0-9]{40,64}", commit):
        raise ValueError("Недопустимый файл репозитория")
    spec = f"{commit}:{filename}"
    size = int(api.run("git", "-C", cache, "cat-file", "-s", spec))
    if not 0 < size <= limit:
        raise ValueError("Файл обновления слишком большой или пуст")
    result = subprocess.run(["git", "-C", str(cache), "cat-file", "blob", spec],
                            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if len(result.stdout) != size:
        raise ValueError("Файл обновления повреждён")
    return result.stdout


def fetch_manifest(api, state, repo):
    """Read both files from one immutable commit, never a mutable mix of branch URLs."""
    if not SAFE_REPO.fullmatch(repo):
        raise ValueError("Запрещённый источник модуля")
    cache = state / "repository.git"
    if cache.is_symlink() or (cache.exists() and not cache.is_dir()):
        raise ValueError("Небезопасный Git-кэш модуля")
    if not cache.exists():
        api.run("git", "init", "--bare", cache)
    environment = api.git_environment({"repo": "https://github.com/" + repo + ".git"})
    api.run("git", "-C", cache, "fetch", "--depth=1", "--no-tags",
            "https://github.com/" + repo + ".git", "refs/heads/main", env=environment, timeout=90)
    commit = api.run("git", "-C", cache, "rev-parse", "FETCH_HEAD")
    return commit, cache, read_blob(api, cache, commit, "manifest.json", 16384)


def unpack(payload, name, stage, digest):
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError("Контрольная сумма архива не совпадает")
    files = []
    total = 0
    seen = set()
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            for info in archive.infolist():
                raw = info.filename
                rel = PurePosixPath(raw)
                if (rel.is_absolute() or "\\" in raw or ":" in raw or ".." in rel.parts
                        or not rel.parts or rel.parts[0] != name or rel.as_posix() != raw.rstrip("/")):
                    raise ValueError("Недопустимый путь в архиве модуля")
                if len(rel.parts) == 1 and info.is_dir():
                    continue
                if len(rel.parts) < 2 or is_protected(raw):
                    raise ValueError("Архив содержит настройки, данные или секреты")
                if info.is_dir():
                    continue
                kind = stat.S_IFMT(info.external_attr >> 16)
                if kind not in (0, stat.S_IFREG) or info.flag_bits & 1:
                    raise ValueError("Архив содержит ссылку или защищённый файл")
                normalized = rel.as_posix().casefold()
                if normalized in seen:
                    raise ValueError("Дублирующийся путь в архиве")
                seen.add(normalized)
                total += info.file_size
                if len(files) >= MAX_FILES or total > MAX_EXPANDED:
                    raise ValueError("Архив превышает допустимый размер")
                dest = stage / "modules" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as inp, dest.open("wb") as out:
                    remaining = info.file_size
                    while remaining:
                        chunk = inp.read(min(remaining, 65536))
                        if not chunk:
                            raise ValueError("Архив повреждён")
                        out.write(chunk)
                        remaining -= len(chunk)
                if dest.suffix == ".py":
                    ast.parse(dest.read_bytes(), filename=raw)
                files.append(f"modules/{raw}")
    except (zipfile.BadZipFile, SyntaxError, RuntimeError, OSError):
        raise ValueError("Некорректный архив или синтаксис Python") from None
    if f"modules/{name}/__init__.py" not in files:
        raise ValueError("Нет точки входа модуля")
    return sorted(files)


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def update_status(state, **fields):
    old = read(state / "status.json", {})
    write(state / "status.json", {**old, **fields, "checked_at": utcnow()})


def record_runtime(root, loaded, failed=()):
    # Written after normal module initialization, not by the untrusted archive.
    path = root / "bot_data" / "module_runtime.json"
    try:
        write(path, {"pid": os.getpid(),
                     "loaded": [m._dir_name for m in loaded if m._dir_name not in failed]})
    except (OSError, ValueError):
        pass


def runtime_ok(root, api, name):
    value = read(root / "bot_data" / "module_runtime.json", {})
    pid = api.run("systemctl", "show", api.SERVICE, "--property=MainPID", "--value")
    if not pid.isdecimal() or value.get("pid") != int(pid) or name not in value.get("loaded", []):
        raise ValueError("Модуль не загрузился после обновления")


def core_files(root, name, core_previous):
    prefix = f"modules/{name}/"
    return {f for f in core_previous.get("files", []) if isinstance(f, str)
            and f.startswith(prefix) and not is_protected(f)}


def previous_files(previous, prefix):
    return {f for f in previous.get("files", []) if isinstance(f, str)
            and f.startswith(prefix) and not is_protected(f)}


def update_one(root, name, api, automatic, core_previous=None):
    path = module_dir(root, name)
    repo = source_for(root, name)
    if path is None or repo is None:
        return
    original_identity = identity(path)
    state = state_dir(root, name)
    interrupted = read(state / "transaction.json")
    if interrupted:
        # The bot may have been stopped by the interrupted swap; recover before checking opt-in.
        if module_dir(root, name) is not None:
            api.rollback(root, state, interrupted)
        return
    pref = preferences(root, name)
    if pref.get("repo") != repo:
        return
    last_status = read(state / "status.json", {})
    pending = isinstance(pref["request"], str) and pref["request"] != last_status.get("request")
    if not pref["enabled"] and not pending:
        return
    request_id = pref["request"] if pending else last_status.get("request")
    install = pref["enabled"] or (pending and pref["action"] == "install")
    state.mkdir(parents=True, exist_ok=True)
    latest = None
    try:
        source_commit, cache, manifest_bytes = fetch_manifest(api, state, repo)
        manifest = validate_manifest(manifest_bytes, name)
        latest = manifest["version"]
        if not install:
            update_status(state, latest=latest, request=request_id, message="Проверено, установка не запрошена")
            return
        previous = read(state / "current.json", {})
        if previous.get("identity") != original_identity or previous.get("repo") != repo:
            previous = {}
        if previous:
            before, after = version_tuple(previous["version"]), version_tuple(latest)
            if after < before or (after == before and manifest["sha256"] != previous["sha256"]):
                raise ValueError("Отклонена старая или изменённая без повышения версии сборка")
            if manifest["sha256"] == previous["sha256"]:
                update_status(state, latest=latest, request=request_id, message="Уже установлена")
                return
        failed = read(state / "failed.json", {})
        if failed.get("commit") == manifest["sha256"] and not (pending and pref["action"] == "install"):
            update_status(state, latest=latest, request=request_id, message="Версия отклонена после ошибки запуска")
            return
        with tempfile.TemporaryDirectory(prefix="module-stage-", dir=state) as d:
            stage = Path(d)
            files = unpack(read_blob(api, cache, source_commit, "module.zip", MAX_ARCHIVE), name, stage, manifest["sha256"])
            prefix = f"modules/{name}/"
            managed = set(files) | previous_files(previous, prefix) | core_files(root, name, core_previous or {})
            req = prefix + "requirements.txt"
            oldreq, newreq = root / req, stage / req
            if (oldreq.exists() != newreq.exists() or
                    (oldreq.exists() and oldreq.read_bytes() != newreq.read_bytes())):
                raise ValueError("Изменились зависимости; требуется ручная установка модуля")
            for filename in managed:
                api.target_path(root, filename)
            current = dict(version=latest, sha256=manifest["sha256"], files=files, repo=repo, identity=original_identity, source_commit=source_commit)
            # If the released archive already matches the installed code, no restart.
            if all((root / f).is_file() and (root / f).read_bytes() == (stage / f).read_bytes() for f in files) and not any(
                    (root / f).exists() for f in managed - set(files)):
                if module_dir(root, name) is None or identity(path) != original_identity:
                    return
                write(state / "current.json", current)
                update_status(state, latest=latest, request=request_id, message="Уже установлена")
                return
            # Recheck opt-in and directory identity immediately before service stop.
            was_active = api.active()
            if automatic and not was_active:
                return
            new_pref = preferences(root, name)
            if ((not new_pref["enabled"] and not (pending and pref["action"] == "install" and
                                                 new_pref["request"] == request_id))
                    or new_pref.get("repo") != repo or source_for(root, name) != repo
                    or identity(path) != original_identity):
                return
            tx = api.backup_code(root, state, sorted(managed), previous, manifest["sha256"], was_active)
            try:
                api.run("systemctl", "stop", api.SERVICE)
                # A concurrent removal/installer may have replaced a directory during the download.
                if module_dir(root, name) is None or identity(path) != original_identity:
                    (state / "transaction.json").unlink(missing_ok=True)
                    if was_active:
                        api.run("systemctl", "start", api.SERVICE)
                    return
                for filename in files:
                    api.replace_file(stage / filename, api.target_path(root, filename))
                    # Old bytecode might share the same timestamp and length with new code.
                    for bytecode in api.bytecode_files(root, filename):
                        bytecode.unlink()
                for filename in managed - set(files):
                    api.remove_code_file(root, filename)
                if was_active:
                    api.run("systemctl", "start", api.SERVICE)
                    api.healthy()
                    runtime_ok(root, api, name)
                write(state / "current.json", current)
                (state / "transaction.json").unlink()
            except BaseException:
                api.rollback(root, state, tx)
                raise
            update_status(state, latest=latest, request=request_id, message=f"Установлена версия {latest}")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        # Never pass network bodies or subprocess arguments into status.
        reason = "Ошибка системной команды" if isinstance(exc, subprocess.SubprocessError) else str(exc)[:180]
        update_status(state, latest=latest, request=request_id, message=f"Ошибка: {reason}")
        print(f"Модуль {name}: обновление не выполнено: {reason}", flush=True)


def recover_all(root, api):
    parent = root / ".deploy" / "module_updates"
    if not parent.is_dir() or parent.is_symlink():
        return
    for directory in parent.iterdir():
        if not directory.is_dir() or directory.is_symlink() or not SAFE_NAME.fullmatch(directory.name):
            continue
        tx = read(directory / "transaction.json")
        if tx:
            if module_dir(root, directory.name) is not None:
                api.rollback(root, directory, tx)
            else:
                # A removed module is not re-created during interruption recovery.
                (directory / "transaction.json").unlink(missing_ok=True)


def update_all(root, api, automatic, core_previous):
    modules = root / "modules"
    if not modules.is_dir() or modules.is_symlink():
        return
    for path in sorted(modules.iterdir()):
        if source_for(root, path.name) is not None:
            update_one(root, path.name, api, automatic, core_previous)

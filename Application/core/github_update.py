import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.request import Request, urlopen
from urllib.parse import quote

from PyQt6.QtCore import QFileSystemWatcher, QObject, QTimer, pyqtSignal

from Application.core.config import PROJECT_ROOT
from Application.core.file_check import (
    MANIFEST_NAME,
    build_files,
    check_launcher,
    is_build_file_name,
    make_manifest,
)
from Application.ui.Settings.AsyncTask import TaskRunnerMixin
from Application.ui.Settings.DebugLogging import log_error, log_warning


GITHUB_REPOSITORY = "kenshin210/Titans_Launcher"
UPDATE_CHANNELS = ("Stable", "Beta", "Custom")
DEFAULT_UPDATE_CHANNEL = "Stable"
UPDATE_INTERVAL_MS = 6 * 60 * 60 * 1000
MAX_API_RESPONSE_BYTES = 5_000_000
MAX_ARCHIVE_BYTES = 100_000_000
MAX_ARCHIVE_FILE_BYTES = 50_000_000
MAX_VERSION_BYTES = 64
RESTART_FREE_FILES = {
    "ArchModuleInstall.sh", "SetupAutostart.sh", "InstallerDialogs.sh",
    "generate_launcher_manifest.py",
    "VERSION",
}


def _parse_version(content):
    if len(content) > MAX_VERSION_BYTES:
        raise ValueError("Launcher VERSION metadata is too large.")
    try:
        version = content.decode("utf-8").strip()
    except UnicodeDecodeError as error:
        raise ValueError("Launcher VERSION metadata must be UTF-8 text.") from error
    if not re.fullmatch(
        r"[0-9]+\.[0-9]+(?:\.[0-9]+)?(?: (?:alpha|beta|rc)(?: [0-9]+)?)?",
        version,
        re.IGNORECASE,
    ):
        raise ValueError("Invalid launcher VERSION metadata; expected a version such as 0.01 beta.")
    return version


def _version_key(version):
    parts = _parse_version(version.encode("utf-8")).split()
    numbers = tuple(int(part) for part in parts[0].split("."))
    numbers += (0,) * (3 - len(numbers))
    stage = {"alpha": 0, "beta": 1, "rc": 2}.get(
        parts[1].lower() if len(parts) > 1 else "",
        3,
    )
    return numbers, stage, int(parts[2]) if len(parts) > 2 else 0


def _remote_is_older(remote_version, installed_version):
    return (
        remote_version is not None
        and installed_version is not None
        and _version_key(remote_version) < _version_key(installed_version)
    )


def _read_url(url, accept, max_bytes):
    request = Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": "TitansLauncher",
        },
    )
    with urlopen(request, timeout=30) as response:
        content = response.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise ValueError(f"GitHub response exceeds the {max_bytes}-byte limit.")
    return content


def _read_json(url):
    content = _read_url(
        url,
        "application/vnd.github+json",
        MAX_API_RESPONSE_BYTES,
    )
    result = json.loads(content)
    if not isinstance(result, dict):
        raise ValueError("GitHub returned an unexpected response.")
    return result


def validate_custom_source(repository, branch):
    if not isinstance(repository, str) or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9_.-]{1,100}",
        repository,
    ) or repository.split("/")[1] in (".", ".."):
        raise ValueError("Enter a public GitHub repository as owner/repository.")
    if (
        not isinstance(branch, str) or not branch or branch == "@"
        or branch.startswith(("-", "/")) or branch.endswith(("/", "."))
        or ".." in branch or "@{" in branch or "//" in branch
        or any(ord(char) < 33 or ord(char) == 127 or char in "~^:?*[\\" for char in branch)
        or any(part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))
    ):
        raise ValueError("Enter a valid Git branch name.")


def fetch_branch_tree(branch, repository=GITHUB_REPOSITORY):
    validate_custom_source(repository, branch)
    api_url = f"https://api.github.com/repos/{repository}"
    ref = _read_json(f"{api_url}/git/ref/heads/{quote(branch, safe='')}")
    ref_object = ref.get("object")
    if not isinstance(ref_object, dict) or ref_object.get("type") != "commit":
        raise ValueError(f"GitHub did not return a valid {branch} branch ref.")
    ref_sha = ref_object.get("sha")
    if not isinstance(ref_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", ref_sha):
        raise ValueError(f"GitHub did not return a valid {branch} branch commit.")
    commit = _read_json(f"{api_url}/commits/{ref_sha}")
    commit_sha = commit.get("sha")
    tree_sha = commit.get("commit", {}).get("tree", {}).get("sha")
    if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)
               for sha in (commit_sha, tree_sha)) or commit_sha != ref_sha:
        raise ValueError(f"GitHub did not return a valid {branch} branch commit.")

    tree = _read_json(f"{api_url}/git/trees/{tree_sha}?recursive=1")
    if tree.get("truncated"):
        raise ValueError("GitHub's repository tree response was truncated.")
    entries = tree.get("tree")
    if not isinstance(entries, list):
        raise ValueError("GitHub did not return a valid repository tree.")

    files = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        if not is_build_file_name(path):
            continue
        if entry.get("type") != "blob" or entry.get("mode") not in {"100644", "100755"}:
            raise ValueError(f"Unsupported launcher file type in GitHub tree: {path}")
        file_sha = entry.get("sha")
        if not isinstance(file_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", file_sha):
            raise ValueError(f"GitHub did not return a valid file hash for {path}.")
        files[path] = file_sha
    if not files:
        raise ValueError(f"GitHub's {branch} branch contains no launcher build files.")

    version = None
    if "VERSION" in files:
        content = _read_url(
            f"https://raw.githubusercontent.com/{repository}/{commit_sha}/VERSION",
            "text/plain", MAX_VERSION_BYTES,
        )
        if _git_blob_sha(content) != files["VERSION"]:
            raise ValueError("GitHub VERSION metadata hash mismatch.")
        version = _parse_version(content)
    else:
        log_warning(f"GitHub {repository} branch {branch} does not provide VERSION metadata.")
    message = commit.get("commit", {}).get("message", "")
    return {
        "sha": commit_sha,
        "message": message.splitlines()[0] if isinstance(message, str) and message else "",
        "files": files,
        "version": version,
    }


def _git_blob_sha(content):
    header = f"blob {len(content)}\0".encode("ascii")
    return hashlib.sha1(header + content).hexdigest()


def _safe_build_path(name):
    if name == MANIFEST_NAME:
        return PurePosixPath(name)
    if not is_build_file_name(name):
        raise ValueError(f"Unsafe or unsupported launcher path: {name}")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name:
        raise ValueError(f"Unsafe launcher path: {name}")
    return path


def _changed_manifest_files(before, after):
    return sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))


def _is_sound_asset(name):
    return PurePosixPath(name).parts[:2] == ("Assets", "Sounds")


class GitHubUpdateService(QObject, TaskRunnerMixin):
    changed = pyqtSignal()
    installed = pyqtSignal()

    def __init__(self, owner=None, root=PROJECT_ROOT, auto_start=True):
        super().__init__(owner if isinstance(owner, QObject) else None)
        self.owner = owner
        self.root = Path(root).resolve()
        self.busy = False
        self.installing = False
        self.available = False
        self.restart_required = False
        self.status = "GitHub update check has not run yet."
        self.remote_info = None
        self.current_version = self._read_installed_version()
        self._version_watcher = QFileSystemWatcher(self)
        if self.root.is_dir():
            self._version_watcher.addPath(str(self.root))
        self._watch_version_file()
        self._version_watcher.fileChanged.connect(self._refresh_installed_version)
        self._version_watcher.directoryChanged.connect(self._refresh_installed_version)
        try:
            self._runtime_manifest = make_manifest(self.root)
        except OSError as error:
            self._runtime_manifest = None
            log_warning(f"Could not record launcher files at startup: {error}")
        self._timer = QTimer(self)
        self._timer.setInterval(UPDATE_INTERVAL_MS)
        self._timer.timeout.connect(self.check)
        if auto_start:
            self._timer.start()
            QTimer.singleShot(15_000, self.check)

    def _read_installed_version(self):
        try:
            return _parse_version((self.root / "VERSION").read_bytes())
        except (OSError, ValueError) as error:
            log_warning(f"Installed launcher version is unavailable: {error}")
            return None

    def _watch_version_file(self):
        path = str(self.root / "VERSION")
        if os.path.isfile(path) and path not in self._version_watcher.files():
            self._version_watcher.addPath(path)

    def _refresh_installed_version(self, _path):
        self._watch_version_file()
        version = self._read_installed_version()
        if version != self.current_version:
            self.current_version = version
            if self.remote_info is not None and not self.busy:
                self._complete_check(self.remote_info)
            else:
                self.changed.emit()

    @property
    def channel(self):
        config = getattr(self.owner, "config", None)
        branch = (
            config.get("_launcher_update_branch", DEFAULT_UPDATE_CHANNEL)
            if isinstance(config, dict)
            else DEFAULT_UPDATE_CHANNEL
        )
        if branch not in UPDATE_CHANNELS:
            log_warning(f"Invalid launcher update channel {branch!r}; using Stable.")
            return DEFAULT_UPDATE_CHANNEL
        return branch

    @property
    def custom_repository(self):
        config = getattr(self.owner, "config", None)
        return config.get("_launcher_custom_repository", "") if isinstance(config, dict) else ""

    @property
    def custom_branch(self):
        config = getattr(self.owner, "config", None)
        return config.get("_launcher_custom_branch", "main") if isinstance(config, dict) else "main"

    @property
    def branch(self):
        return self.custom_branch if self.channel == "Custom" else self.channel

    @property
    def repository(self):
        return self.custom_repository if self.channel == "Custom" else GITHUB_REPOSITORY

    def set_branch(self, branch):
        if branch not in UPDATE_CHANNELS[:2]:
            raise ValueError(f"Unsupported launcher update channel: {branch}")
        if self.busy:
            raise RuntimeError("Wait for the current launcher update task to finish.")
        config = getattr(self.owner, "config", None)
        if not isinstance(config, dict):
            raise RuntimeError("Launcher update settings are unavailable.")
        if config.get("_launcher_update_branch", DEFAULT_UPDATE_CHANNEL) == branch:
            return

        config["_launcher_update_branch"] = branch
        save_config = getattr(self.owner, "save_config_file", None)
        if callable(save_config):
            save_config()
        self.available = False
        self.remote_info = None
        self.status = f"Checking the {branch} update channel..."
        self.changed.emit()
        self.check()

    def set_custom_source(self, repository, branch):
        if self.busy:
            raise RuntimeError("Wait for the current launcher update task to finish.")
        if not isinstance(repository, str) or not isinstance(branch, str):
            raise ValueError("Enter a public GitHub repository and branch.")
        repository, branch = repository.strip(), branch.strip()
        validate_custom_source(repository, branch)
        config = getattr(self.owner, "config", None)
        if not isinstance(config, dict):
            raise RuntimeError("Launcher update settings are unavailable.")
        if (self.channel, self.custom_repository, self.custom_branch) == ("Custom", repository, branch):
            return
        config.update({
            "_launcher_update_branch": "Custom",
            "_launcher_custom_repository": repository,
            "_launcher_custom_branch": branch,
        })
        save_config = getattr(self.owner, "save_config_file", None)
        if callable(save_config):
            save_config()
        self.available = False
        self.remote_info = None
        self.status = f"Checking {repository} branch {branch}..."
        self.changed.emit()
        self.check()

    def check(self):
        if self.busy:
            return
        branch, repository, channel = self.branch, self.repository, self.channel
        try:
            validate_custom_source(repository, branch)
        except ValueError as error:
            self.available = False
            self.remote_info = None
            self.status = f"Could not check GitHub for launcher updates: {error}"
            log_warning(self.status)
            self.changed.emit()
            return
        self.busy = True
        self.status = f"Checking GitHub {repository} branch {branch} for launcher updates..."
        self.changed.emit()
        self.run_async(lambda: self._check_remote(branch, repository, channel), self._complete_check)

    def _check_remote(self, branch, repository, channel):
        remote = fetch_branch_tree(branch, repository)
        local_files = {}
        for name in build_files(self.root):
            local_files[name] = _git_blob_sha((self.root / name).read_bytes())
        changed_files = sorted(
            name
            for name in set(remote["files"]) | set(local_files)
            if remote["files"].get(name) != local_files.get(name)
        )
        return {**remote, "branch": branch, "repository": repository,
                "channel": channel, "changed_files": changed_files,
                "removed_files": sorted(set(local_files) - set(remote["files"]))}

    def _complete_check(self, result):
        self.busy = False
        if isinstance(result, Exception):
            self.available = False
            self.remote_info = None
            self.status = f"Could not check GitHub for launcher updates: {result}"
            log_warning(self.status)
        else:
            self.remote_info = result
            older = _remote_is_older(result.get("version"), self.current_version)
            self.available = bool(result["changed_files"]) and not older
            if self.available:
                self.status = (
                    f"Launcher update available on GitHub {result['repository']} "
                    f"branch {result['branch']} "
                    f"({result['sha'][:7]}; {len(result['changed_files'])} changed files)."
                )
                self._notify_available(result["sha"], result["branch"], result["repository"])
            elif older:
                self.status = (
                    f"The launcher is up to date; GitHub {result['repository']} branch "
                    f"{result['branch']} has an older version ({result['version']})."
                )
            else:
                self.status = (
                    f"The launcher is up to date with GitHub {result['repository']} branch {result['branch']}."
                )
        self.changed.emit()

    def _notify_available(self, commit_sha, branch, repository):
        config = getattr(self.owner, "config", None)
        notified = config.get("_github_launcher_update_notified", {}) if isinstance(config, dict) else {}
        key = branch if repository == GITHUB_REPOSITORY else f"{repository}/{branch}"
        previous_sha = notified.get(key) if isinstance(notified, dict) else None
        if previous_sha == commit_sha:
            return

        if isinstance(config, dict):
            config["_github_launcher_update_notified"] = {
                **(notified if isinstance(notified, dict) else {}),
                key: commit_sha,
            }
            save_config = getattr(self.owner, "save_config_file", None)
            if callable(save_config):
                save_config()

        notify_send = shutil.which("notify-send")
        if notify_send is None:
            log_warning("Launcher update is available, but notify-send is not installed.")
            return
        try:
            subprocess.Popen(
                [
                    notify_send,
                    "Titans Launcher update available",
                    f"GitHub {repository} branch {branch} has a new launcher update ({commit_sha[:7]}).",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            log_warning(f"Could not show the launcher update notification: {error}")

    def install(self):
        self._refresh_installed_version(str(self.root / "VERSION"))
        if self.busy or not self.available or self.remote_info is None:
            return
        self.busy = True
        self.installing = True
        self.status = "Installing the confirmed GitHub launcher update..."
        self.changed.emit()
        remote_info = self.remote_info
        self.run_async(
            lambda: self._install_remote(remote_info),
            self._complete_install,
        )

    def _complete_install(self, result):
        self.busy = False
        self.installing = False
        if isinstance(result, Exception):
            self.status = f"Launcher update failed: {result}"
            log_error(self.status)
        else:
            self.available = False
            self.remote_info = None
            self.current_version = self._read_installed_version()
            installed_manifest = result.get("installed_manifest")
            changed_files = result.get("changed_files")
            if (
                self._runtime_manifest is None
                or not isinstance(installed_manifest, dict)
                or not isinstance(changed_files, list)
            ):
                self.restart_required = True
            else:
                runtime_changes = _changed_manifest_files(self._runtime_manifest, installed_manifest)
                all_changes = set(changed_files) | set(runtime_changes)
                self.restart_required = self.restart_required or any(
                    name not in RESTART_FREE_FILES and not _is_sound_asset(name)
                    for name in all_changes
                )
                sound_changes = [name for name in all_changes if _is_sound_asset(name)]
                if sound_changes:
                    player = getattr(self.owner, "nav_sound", None)
                    forget = getattr(player, "forget", None)
                    if not callable(forget):
                        log_warning("Could not refresh navigation sounds; restart is required.")
                        self.restart_required = True
                    else:
                        try:
                            for name in sound_changes:
                                forget(self.root / name)
                        except (OSError, RuntimeError) as error:
                            log_warning(f"Could not refresh navigation sounds: {error}")
                            self.restart_required = True
            self.status = (
                f"Launcher update installed from GitHub {result.get('repository', GITHUB_REPOSITORY)} "
                f"branch {result['branch']} "
                f"({result['sha'][:7]}). "
                + ("Restart Titans Launcher to apply it." if self.restart_required
                   else "Update complete; no launcher restart is needed.")
            )
        self.changed.emit()
        if not isinstance(result, Exception) and self.restart_required:
            self.installed.emit()

    def _install_remote(self, remote_info):
        if not self.root.is_dir():
            raise RuntimeError(f"Launcher installation directory does not exist: {self.root}")
        if _remote_is_older(remote_info.get("version"), self._read_installed_version()):
            raise RuntimeError("The selected source has an older launcher version. Check again before installing.")
        if (self.root / ".git").exists():
            return self._update_git_checkout(remote_info)
        return self._update_archive(remote_info)

    def _run_git(self, *args):
        result = subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if result.returncode:
            message = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(message or "Git command failed.")
        return result.stdout.strip()

    def _update_git_checkout(self, remote_info):
        if self._run_git("status", "--porcelain", "--untracked-files=normal"):
            raise RuntimeError(
                "This Git checkout has local changes. Preserve them and update it manually."
            )

        previous_manifest = make_manifest(self.root)
        branch = remote_info["branch"]
        repository = remote_info.get("repository", GITHUB_REPOSITORY)
        validate_custom_source(repository, branch)
        self._run_git("fetch", "--no-tags", f"https://github.com/{repository}.git", f"refs/heads/{branch}")
        if remote_info.get("version") is not None and self._run_git("rev-parse", "FETCH_HEAD") != remote_info["sha"]:
            raise RuntimeError("The versioned update changed since the check. Check again before installing.")
        if remote_info.get("channel") == "Custom":
            if self._run_git("rev-parse", "FETCH_HEAD") != remote_info["sha"]:
                raise RuntimeError("The custom branch changed since the update check. Check again before installing.")
            self._run_git("switch", "--detach", "FETCH_HEAD")
        elif self._run_git("branch", "--list", branch):
            self._run_git("switch", branch)
            self._run_git("merge", "--ff-only", "FETCH_HEAD")
        else:
            self._run_git("switch", "--create", branch, "FETCH_HEAD")
        if (self.root / "VERSION").is_file():
            _parse_version((self.root / "VERSION").read_bytes())
        installed_manifest = make_manifest(self.root)
        manifest_path = self.root / MANIFEST_NAME
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=self.root,
            prefix=".launcher-manifest-",
            suffix=".tmp",
            delete=False,
        ) as manifest_file:
            temporary_manifest = Path(manifest_file.name)
            json.dump(installed_manifest, manifest_file, indent=2, sort_keys=True)
            manifest_file.write("\n")
        try:
            os.replace(temporary_manifest, manifest_path)
        finally:
            temporary_manifest.unlink(missing_ok=True)
        errors, _ = check_launcher(self.root)
        if errors:
            raise RuntimeError(
                "The GitHub update completed, but launcher verification failed: "
                + "; ".join(errors[:5])
            )
        return {
            "sha": self._run_git("rev-parse", "HEAD"),
            "branch": branch,
            "repository": repository,
            "mode": "git",
            "changed_files": _changed_manifest_files(previous_manifest, installed_manifest),
            "installed_manifest": installed_manifest,
        }

    def _update_archive(self, remote_info):
        repository = remote_info.get("repository", GITHUB_REPOSITORY)
        validate_custom_source(repository, remote_info["branch"])
        if not re.fullmatch(r"[0-9a-f]{40}", remote_info["sha"]):
            raise ValueError("Invalid GitHub commit hash.")
        errors, _ = check_launcher(self.root)
        if errors:
            raise RuntimeError(
                "The installed launcher has local file-check errors. Resolve them before "
                "updating: "
                + "; ".join(errors[:5])
            )

        archive_data = _read_url(
            f"https://codeload.github.com/{repository}/zip/{remote_info['sha']}",
            "application/zip",
            MAX_ARCHIVE_BYTES,
        )
        remote_files = remote_info["files"]
        staged_data = {}

        with zipfile.ZipFile(BytesIO(archive_data)) as archive:
            names = archive.namelist()
            top_level = {
                PurePosixPath(name).parts[0]
                for name in names
                if PurePosixPath(name).parts
            }
            if len(top_level) != 1:
                raise ValueError("GitHub archive has an unexpected directory structure.")
            prefix = next(iter(top_level)) + "/"
            total_size = 0
            for name, expected_sha in remote_files.items():
                safe_path = _safe_build_path(name)
                archive_name = prefix + safe_path.as_posix()
                try:
                    info = archive.getinfo(archive_name)
                except KeyError as error:
                    raise ValueError(f"GitHub archive is missing {name}.") from error
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode) or info.is_dir():
                    raise ValueError(f"GitHub archive contains an unsafe entry for {name}.")
                if info.file_size > MAX_ARCHIVE_FILE_BYTES:
                    raise ValueError(f"GitHub archive file is too large: {name}")
                total_size += info.file_size
                if total_size > MAX_ARCHIVE_BYTES:
                    raise ValueError("GitHub archive contains too much launcher data.")
                content = archive.read(info)
                if _git_blob_sha(content) != expected_sha:
                    raise ValueError(f"GitHub archive hash mismatch for {name}.")
                staged_data[name] = content

        if "VERSION" in staged_data:
            _parse_version(staged_data["VERSION"])
        manifest = {
            name: hashlib.sha256(content).hexdigest()
            for name, content in staged_data.items()
        }
        manifest_content = (
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        with tempfile.TemporaryDirectory(
            prefix=".titans-update-",
            dir=self.root,
        ) as temporary_directory:
            temporary_root = Path(temporary_directory)
            for name, content in staged_data.items():
                stage_path = temporary_root / "stage" / name
                stage_path.parent.mkdir(parents=True, exist_ok=True)
                stage_path.write_bytes(content)
            staged_manifest = temporary_root / "stage" / MANIFEST_NAME
            staged_manifest.write_bytes(manifest_content)

            old_manifest = json.loads((self.root / MANIFEST_NAME).read_text(encoding="utf-8"))
            if not isinstance(old_manifest, dict):
                raise ValueError("The installed launcher manifest is invalid.")
            old_names = set(old_manifest)
            for name in old_names:
                _safe_build_path(name)
            target_names = sorted(
                set(remote_files) | (old_names - set(remote_files)) | {MANIFEST_NAME}
            )
            original_exists = {}
            for name in target_names:
                target = self.root / _safe_build_path(name)
                if target.is_symlink():
                    raise ValueError(f"Refusing to replace a symlink: {name}")
                original_exists[name] = target.exists()
                if target.exists():
                    if not target.is_file():
                        raise ValueError(f"Refusing to replace a non-file: {name}")
                    backup = temporary_root / "backup" / name
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, backup)

            try:
                for name in sorted(remote_files):
                    target = self.root / _safe_build_path(name)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(temporary_root / "stage" / name, target)
                os.replace(staged_manifest, self.root / MANIFEST_NAME)
                for name in old_names - set(remote_files):
                    (self.root / _safe_build_path(name)).unlink(missing_ok=True)
                errors, _ = check_launcher(self.root)
                if errors:
                    raise RuntimeError(
                        "Updated launcher failed verification: " + "; ".join(errors[:5])
                    )
            except Exception as error:
                rollback_errors = []
                for name in reversed(target_names):
                    target = self.root / _safe_build_path(name)
                    try:
                        if original_exists[name]:
                            backup = temporary_root / "backup" / name
                            if backup.exists():
                                os.replace(backup, target)
                        elif target.exists():
                            target.unlink()
                    except OSError as rollback_error:
                        rollback_errors.append(f"{name}: {rollback_error}")
                if rollback_errors:
                    raise RuntimeError(
                        f"{error}; rollback was incomplete: {'; '.join(rollback_errors)}"
                    ) from error
                raise

        return {
            "sha": remote_info["sha"],
            "branch": remote_info["branch"],
            "repository": repository,
            "mode": "archive",
            "changed_files": _changed_manifest_files(old_manifest, manifest),
            "installed_manifest": manifest,
        }

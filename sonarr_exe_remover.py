#!/usr/bin/env python3
"""Remove a Sonarr torrent when Deluge reports it is a single .exe file.

Reads Sonarr's own API key, Deluge password, and ntfy settings from the
Sonarr data directory. Does not search for a replacement release.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

LOG = logging.getLogger("sonarr-exe-remover")
DEFAULT_DATA_DIR = Path.home() / ".config" / "Sonarr"
QUEUE_PAGE_SIZE = 250
NTFY_TITLE = "Sonarr - Download Removed"


@dataclass(frozen=True)
class Settings:
    api_key: str
    sonarr_url: str
    deluge_url: str
    deluge_password: str
    deluge_label: str
    ntfy_server: str
    ntfy_topics: tuple[str, ...]
    ntfy_priority: int
    ntfy_click: str


def classify_files(files: list[dict] | None) -> str:
    """Return wait, remove, or keep.

    wait: Deluge has not announced a file list yet.
    remove: the torrent is exactly one file and that file name ends in .exe.
    keep: anything else, including a real episode with no extension.
    """
    if not files:
        return "wait"
    if len(files) != 1:
        return "keep"
    path = str(files[0].get("path") or "")
    return "remove" if _is_exe_name(path) else "keep"


def _is_exe_name(path: str) -> bool:
    name = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip().lower()
    return len(name) > 4 and name.endswith(".exe")


def same_hash(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    return left.strip().lower() == right.strip().lower()


def queue_matches(records: list[dict], info_hash: str) -> list[dict]:
    """Queue rows for this torrent only, not other grabs of the same series."""
    return [row for row in records if same_hash(row.get("downloadId"), info_hash)]


def removal_target(records: list[dict], info_hash: str) -> dict | None:
    matches = queue_matches(records, info_hash)
    return matches[0] if matches else None


def ntfy_message(release_name: str) -> str:
    return f"{release_name}\nSingle .exe file. Deleted and blocklisted."


def blocklist_click_url(click_url: str) -> str:
    """Use Sonarr's public address plus its blocklist page. Empty means no link."""
    base = click_url.strip()
    if not base:
        return ""
    parts = urllib.parse.urlsplit(base)
    suffix = "/activity/blocklist"
    path = parts.path.rstrip("/")
    if not path.endswith(suffix):
        path = f"{path}{suffix}"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def load_settings(data_dir: Path) -> Settings:
    api_key = ET.parse(data_dir / "config.xml").findtext("ApiKey")
    if not api_key:
        raise RuntimeError(f"No ApiKey in {data_dir / 'config.xml'}")

    database = data_dir / "sonarr.db"
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=10)
    try:
        client = connection.execute(
            """
            select Settings from DownloadClients
            where Implementation = 'Deluge' and Enable = 1
            order by Id
            limit 1
            """
        ).fetchone()
        if client is None:
            raise RuntimeError("No enabled Deluge download client in Sonarr")
        deluge = json.loads(client[0])
        notification = connection.execute(
            """
            select Settings from Notifications
            where Implementation = 'Ntfy'
            order by Id
            limit 1
            """
        ).fetchone()
    finally:
        connection.close()

    if not deluge.get("password"):
        raise RuntimeError("Deluge download client has no password")
    topics: tuple[str, ...] = ()
    priority = 3
    click = ""
    server = ""
    if notification is not None:
        ntfy = json.loads(notification[0])
        topics = tuple(str(topic) for topic in ntfy.get("topics") or [] if topic)
        priority = int(ntfy.get("priority") or 3)
        click = blocklist_click_url(str(ntfy.get("clickUrl") or ""))
        server = str(ntfy.get("serverUrl") or "").rstrip("/")
    if not server or not topics:
        raise RuntimeError("Sonarr has no usable ntfy notification")

    host = str(deluge.get("host") or "").strip()
    port = deluge.get("port")
    label = str(deluge.get("tvCategory") or "").strip()
    if not host or not port or not label:
        raise RuntimeError("Deluge download client is missing a host, port, or category")
    scheme = "https" if deluge.get("useSsl") else "http"
    base = str(deluge.get("urlBase") or "").strip("/")
    deluge_url = f"{scheme}://{host}:{port}"
    if base:
        deluge_url = f"{deluge_url}/{base}"

    return Settings(
        api_key=api_key.strip(),
        sonarr_url="http://127.0.0.1:8989",
        deluge_url=deluge_url,
        deluge_password=str(deluge["password"]),
        deluge_label=label,
        ntfy_server=server,
        ntfy_topics=topics,
        ntfy_priority=priority,
        ntfy_click=click,
    )


class Deluge:
    def __init__(self, base_url: str, password: str) -> None:
        self._url = base_url.rstrip("/") + "/json"
        self._password = password
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        self._seen_login = False

    def login(self) -> None:
        result = self._call("auth.login", [self._password], auth=False)
        if result is not True:
            raise RuntimeError("Deluge web login failed")
        self._seen_login = True

    def torrents(self, label: str) -> dict[str, dict]:
        self._ensure_login()
        result = self._call(
            "core.get_torrents_status",
            [{"label": label}, ["name", "state", "label", "hash", "save_path"]],
        )
        return result or {}

    def files(self, torrent_id: str) -> list[dict]:
        self._ensure_login()
        result = self._call("core.get_torrent_status", [torrent_id, ["files"]]) or {}
        return list(result.get("files") or [])

    def pause(self, torrent_id: str) -> None:
        self._ensure_login()
        self._call("core.pause_torrent", [[torrent_id]])

    def remove(self, torrent_id: str) -> None:
        self._ensure_login()
        self._call("core.remove_torrent", [torrent_id, True])

    def has_torrent(self, torrent_id: str) -> bool:
        self._ensure_login()
        result = self._call("core.get_torrent_status", [torrent_id, ["hash"]])
        return bool(result and result.get("hash"))

    def _ensure_login(self) -> None:
        if not self._seen_login:
            self.login()

    def _call(self, method: str, params: list, auth: bool = True) -> object:
        if auth:
            self._ensure_login()
        payload = json.dumps({"method": method, "params": params, "id": 1}).encode()
        request = urllib.request.Request(
            self._url,
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with self._opener.open(request, timeout=30) as response:
            body = json.load(response)
        error = body.get("error")
        if error:
            message = error.get("message") if isinstance(error, dict) else str(error)
            if auth and "authenticated" in str(message).lower():
                self._seen_login = False
                self.login()
                return self._call(method, params, auth=False)
            raise RuntimeError(f"Deluge {method} failed: {message}")
        return body.get("result")


class Sonarr:
    def __init__(self, base_url: str, api_key: str) -> None:
        self._base = base_url.rstrip("/")
        self._api_key = api_key

    def queue(self) -> list[dict]:
        records: list[dict] = []
        page = 1
        while True:
            payload = self._request(
                "GET",
                "/api/v3/queue",
                {
                    "page": page,
                    "pageSize": QUEUE_PAGE_SIZE,
                    "includeUnknownSeriesItems": "true",
                },
            )
            batch = list(payload.get("records") or [])
            records.extend(batch)
            total = int(payload.get("totalRecords") or 0)
            if not batch or page * QUEUE_PAGE_SIZE >= total:
                return records
            page += 1

    def download_was_failed(self, download_id: str) -> bool:
        # The blocklist API does not return the torrent hash. A failed history
        # row for this download id is the record Sonarr writes when it blocklists.
        payload = self._request(
            "GET",
            "/api/v3/history",
            {
                "page": 1,
                "pageSize": 20,
                "downloadId": download_id,
                "eventType": 4,
            },
        )
        for row in payload.get("records") or []:
            if row.get("eventType") == "downloadFailed" and same_hash(row.get("downloadId"), download_id):
                return True
        return False

    def remove_and_blocklist(self, queue_id: int) -> None:
        # skipRedownload stops Sonarr searching for another release.
        # history/failed cannot say that, so this queue removal is the only call.
        self._request(
            "DELETE",
            f"/api/v3/queue/{queue_id}",
            {
                "removeFromClient": "true",
                "blocklist": "true",
                "skipRedownload": "true",
                "changeCategory": "false",
            },
        )

    def _request(self, method: str, path: str, query: dict | None = None) -> dict:
        url = self._base + path
        if query:
            url = url + "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url,
            method=method,
            headers={"X-Api-Key": self._api_key, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:500]
            raise RuntimeError(f"Sonarr {method} {path} HTTP {exc.code}: {detail}") from exc
        if not raw:
            return {}
        return json.loads(raw)


def send_ntfy(settings: Settings, release_name: str) -> None:
    message = ntfy_message(release_name)
    for topic in settings.ntfy_topics:
        query = {
            "title": NTFY_TITLE,
            "message": message,
            "priority": str(settings.ntfy_priority),
        }
        if settings.ntfy_click:
            query["click"] = settings.ntfy_click
        url = f"{settings.ntfy_server}/{urllib.parse.quote(topic)}?{urllib.parse.urlencode(query)}"
        request = urllib.request.Request(url, method="POST", data=b"")
        with urllib.request.urlopen(request, timeout=20) as response:
            response.read()


def _other_series_rows(records: list[dict], target: dict) -> list[dict]:
    series_id = target.get("seriesId")
    return [
        row
        for row in records
        if row.get("seriesId") == series_id and row.get("id") != target.get("id")
        and not same_hash(row.get("downloadId"), target.get("downloadId"))
    ]


def describe_target(name: str, info_hash: str, target: dict, others: list[dict]) -> str:
    lines = [
        f"single exe: {name}",
        f"hash: {info_hash}",
        f"queue id: {target.get('id')} title: {target.get('title')}",
        "action: remove from Deluge with data, blocklist this download, do not search",
    ]
    if others:
        lines.append("left alone (same series, different download):")
        for row in others:
            lines.append(f"  queue id {row.get('id')}: {row.get('title')}")
    else:
        lines.append("no other queue item for this series")
    return "\n".join(lines)


def _delete_leftover_exe(path: Path) -> None:
    if not path.is_file():
        return
    if not _is_exe_name(path.name):
        raise RuntimeError(f"Refusing to delete non-exe leftover: {path}")
    path.unlink()


def handle_torrent(
    *,
    settings: Settings,
    deluge: Deluge,
    sonarr: Sonarr,
    torrent_id: str,
    name: str,
    info_hash: str,
    save_path: str,
    file_path: str,
    dry_run: bool,
) -> str:
    records = sonarr.queue()
    target = removal_target(records, info_hash)
    if target is None:
        if not dry_run:
            # Stop it seeding while Sonarr's queue catches up. Do not delete yet:
            # without the queue item, Sonarr cannot blocklist this download
            # without searching for a replacement.
            deluge.pause(torrent_id)
        return f"waiting for Sonarr queue: {name} hash {info_hash}"

    summary = describe_target(name, info_hash, target, _other_series_rows(records, target))
    if dry_run:
        return "dry-run\n" + summary

    LOG.info("pausing %s", name)
    deluge.pause(torrent_id)
    queue_id = int(target["id"])
    LOG.info("blocklisting queue id %s without a new search", queue_id)
    sonarr.remove_and_blocklist(queue_id)

    canonical_id = str(target.get("downloadId") or info_hash)
    listed = False
    for _ in range(5):
        if sonarr.download_was_failed(canonical_id):
            listed = True
            break
        time.sleep(1)
    if not listed:
        raise RuntimeError(f"Sonarr did not blocklist download {canonical_id} for {name}")

    if deluge.has_torrent(torrent_id):
        LOG.info("Deluge still has %s; removing it with data", info_hash)
        deluge.remove(torrent_id)
    if deluge.has_torrent(torrent_id):
        raise RuntimeError(f"Deluge still has {name} after removal")

    for candidate in _leftover_candidates(save_path, file_path, str(target.get("outputPath") or "")):
        if candidate.is_file():
            LOG.info("deleting leftover file %s", candidate)
            _delete_leftover_exe(candidate)

    send_ntfy(settings, name)
    return "removed\n" + summary


def _leftover_candidates(save_path: str, file_path: str, output_path: str) -> list[Path]:
    found: list[Path] = []
    if output_path and _is_exe_name(output_path):
        found.append(Path(output_path))
    relative = _leftover_path(save_path, file_path)
    if relative is not None and relative not in found:
        found.append(relative)
    return found


def _leftover_path(save_path: str, file_path: str) -> Path | None:
    if not save_path or not file_path:
        return None
    root = Path(save_path)
    candidate = Path(file_path)
    if not candidate.is_absolute():
        candidate = root / file_path
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return candidate


def run_once(
    settings: Settings,
    deluge: Deluge,
    sonarr: Sonarr,
    dry_run: bool,
    announced_waits: set[str],
    last_summary: list,
) -> int:
    deluge.login()
    torrents = deluge.torrents(settings.deluge_label)
    failures = 0
    acted = 0
    kept = 0
    waiting = 0
    for torrent_id, info in torrents.items():
        name = str(info.get("name") or torrent_id)
        info_hash = str(info.get("hash") or torrent_id)
        try:
            files = deluge.files(torrent_id)
        except Exception:
            LOG.exception("could not read files for %s", name)
            failures += 1
            continue
        verdict = classify_files(files)
        if verdict == "wait":
            waiting += 1
            if info_hash not in announced_waits:
                LOG.info("no file list yet: %s", name)
                announced_waits.add(info_hash)
            continue
        announced_waits.discard(info_hash)
        if verdict == "keep":
            kept += 1
            continue
        acted += 1
        file_path = str(files[0].get("path") or "")
        try:
            report = handle_torrent(
                settings=settings,
                deluge=deluge,
                sonarr=sonarr,
                torrent_id=str(torrent_id),
                name=name,
                info_hash=info_hash,
                save_path=str(info.get("save_path") or ""),
                file_path=file_path,
                dry_run=dry_run,
            )
        except Exception:
            LOG.exception("failed to handle %s", name)
            failures += 1
            continue
        LOG.info("%s", report)
    summary = (len(torrents), kept, waiting, acted, failures)
    if not last_summary or last_summary[0] != summary:
        LOG.info(
            "pass complete: %s torrents, %s keep, %s waiting for files, %s single exe, %s failures",
            *summary,
        )
        if last_summary:
            last_summary[0] = summary
        else:
            last_summary.append(summary)
    return 1 if failures else 0


def take_lock() -> object:
    path = Path.home() / ".config" / "sonarr-exe-remover" / "lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("sonarr-exe-remover is already running")
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Remove single-exe torrents grabbed by Sonarr.")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--interval", type=float, default=5 * 60)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    lock_handle = take_lock()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    settings = load_settings(args.data_dir)
    deluge = Deluge(settings.deluge_url, settings.deluge_password)
    sonarr = Sonarr(settings.sonarr_url, settings.api_key)
    announced_waits: set[str] = set()
    last_summary: list = []
    if args.dry_run:
        LOG.info("dry-run: nothing will be paused, deleted, blocklisted, or sent")
    while True:
        try:
            code = run_once(settings, deluge, sonarr, args.dry_run, announced_waits, last_summary)
        except Exception:
            LOG.exception("pass failed")
            code = 1
        if args.once:
            return code
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())

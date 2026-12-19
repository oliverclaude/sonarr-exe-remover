#!/usr/bin/env python3
"""Remove a Sonarr torrent that is a single .exe, or mostly one .exe.

Reads Sonarr's own API key, Deluge password, and ntfy settings from the
Sonarr data directory. Does not search for a replacement release.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

LOG = logging.getLogger("sonarr-exe-remover")
VERSION = "v1.2"
HISTORY_GRABBED = 1
HISTORY_IMPORTED = 3
RELEASE_TYPE_IDS = {
    "unknown": 0,
    "singleepisode": 1,
    "multiepisode": 2,
    "seasonpack": 3,
}
DEFAULT_DATA_DIR = Path.home() / ".config" / "Sonarr"
QUEUE_PAGE_SIZE = 250
NTFY_TITLE = "Sonarr - Download Removed"
EXE_SHARE_PERCENT = 75


@dataclass(frozen=True)
class Settings:
    api_key: str
    sonarr_url: str
    deluge_url: str
    deluge_password: str
    deluge_label: str
    deluge_imported_label: str
    sonarr_db: Path
    ntfy_server: str
    ntfy_topics: tuple[str, ...]
    ntfy_priority: int
    ntfy_click: str


def classify_files(files: list[dict] | None) -> str:
    """Return wait, remove, remove-share, or keep.

    wait: Deluge has not announced a file list yet.
    remove: the torrent is exactly one file and that file name ends in .exe.
    remove-share: one .exe is at least 75% of the total file size.
    keep: anything else, including a real episode with a small .exe beside it.
    """
    if not files:
        return "wait"
    if len(files) == 1:
        path = str(files[0].get("path") or "")
        return "remove" if _is_exe_name(path) else "keep"
    if qualifying_exe(files) is not None:
        return "remove-share"
    return "keep"


def _file_size(entry: dict) -> int:
    try:
        size = int(entry.get("size") or 0)
    except (TypeError, ValueError):
        return 0
    return size if size > 0 else 0


def qualifying_exe(files: list[dict]) -> tuple[str, int, int] | None:
    """The .exe whose size is at least 75% of the torrent, if there is one.

    Sizes are the full file sizes from Deluge, not the downloaded amount.
    One file has to cross the line on its own. Exe sizes are not added together.
    """
    total = 0
    exes: list[tuple[int, str]] = []
    for entry in files:
        size = _file_size(entry)
        total += size
        path = str(entry.get("path") or "")
        if _is_exe_name(path):
            exes.append((size, path))
    if total <= 0:
        return None
    exes.sort(reverse=True)
    for size, path in exes:
        if size * 100 >= total * EXE_SHARE_PERCENT:
            return path, size, total
    return None


def format_share(size: int, total: int) -> str:
    tenths = size * 1000 // total
    return f"{tenths // 10}.{tenths % 10}%"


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


def ntfy_message(release_name: str, verdict: str = "remove", imported: bool = False) -> str:
    if verdict == "remove-share":
        reason = "The .exe is at least 75% of the torrent."
    else:
        reason = "Single .exe file."
    text = f"{release_name}\n{reason} Deleted and blocklisted."
    if imported:
        text += " Imported episode deleted."
    return text


def watched_labels(download_label: str, imported_label: str) -> tuple[str, ...]:
    """The download category and, when Sonarr has one, the post-import category."""
    labels: list[str] = []
    for label in (download_label, imported_label):
        name = label.strip()
        if name and name not in labels:
            labels.append(name)
    return tuple(labels)


def imported_episode_files(records: list[dict], download_id: str) -> list[tuple[int, str]]:
    """Episode files Sonarr imported from this download, and no others."""
    found: list[tuple[int, str]] = []
    seen: set[int] = set()
    for row in records:
        if row.get("eventType") != "downloadFolderImported":
            continue
        if not same_hash(row.get("downloadId"), download_id):
            continue
        data = row.get("data") or {}
        try:
            file_id = int(data.get("fileId") or 0)
        except (TypeError, ValueError):
            continue
        if file_id <= 0 or file_id in seen:
            continue
        seen.add(file_id)
        found.append((file_id, str(data.get("importedPath") or "")))
    return found


def blocklist_from_grab(records: list[dict], download_id: str, now: datetime) -> dict | None:
    """Fields for one Blocklist row. Sonarr matches a torrent by its hash."""
    grabs = [
        row
        for row in records
        if row.get("eventType") == "grabbed" and same_hash(row.get("downloadId"), download_id)
    ]
    if not grabs:
        return None
    episode_ids: list[int] = []
    for row in grabs:
        try:
            episode_id = int(row.get("episodeId") or 0)
        except (TypeError, ValueError):
            continue
        if episode_id > 0 and episode_id not in episode_ids:
            episode_ids.append(episode_id)
    row = grabs[0]
    data = row.get("data") or {}
    try:
        series_id = int(row.get("seriesId") or 0)
    except (TypeError, ValueError):
        series_id = 0
    if series_id <= 0 or not episode_ids:
        return None
    size = data.get("size")
    try:
        torrent_size = int(size) if size not in (None, "") else None
    except (TypeError, ValueError):
        torrent_size = None
    published = str(data.get("publishedDate") or "").strip()
    release_type = RELEASE_TYPE_IDS.get(str(data.get("releaseType") or "").strip().lower(), 0)
    try:
        indexer_flags = int(data.get("indexerFlags") or 0)
    except (TypeError, ValueError):
        indexer_flags = 0
    info_hash = str(row.get("downloadId") or download_id).strip()
    return {
        "series_id": series_id,
        "episode_ids": json.dumps(episode_ids),
        "source_title": str(row.get("sourceTitle") or ""),
        "quality": json.dumps(quality_for_blocklist(row.get("quality") or {}), separators=(",", ":")),
        "date": sonarr_timestamp(now),
        "published": sonarr_timestamp(datetime.fromisoformat(published.replace("Z", "+00:00"))) if published else None,
        "size": torrent_size,
        "protocol": int(data.get("protocol") or 2),
        "indexer": str(data.get("indexer") or ""),
        "message": "sonarr-exe-remover",
        "info_hash": info_hash,
        "languages": json.dumps(language_ids(row.get("languages") or [])),
        "indexer_flags": indexer_flags,
        "release_type": release_type,
    }


def quality_for_blocklist(quality: dict) -> dict:
    inner = quality.get("quality")
    quality_id = int(inner.get("id")) if isinstance(inner, dict) else int(inner)
    revision = quality.get("revision") or {}
    return {
        "quality": quality_id,
        "revision": {
            "version": int(revision.get("version") or 1),
            "real": int(revision.get("real") or 0),
            "isRepack": bool(revision.get("isRepack") or False),
        },
    }


def language_ids(languages: list) -> list[int]:
    ids: list[int] = []
    for language in languages:
        if isinstance(language, dict):
            ids.append(int(language["id"]))
        else:
            ids.append(int(language))
    return ids


def sonarr_timestamp(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment.strftime("%Y-%m-%d %H:%M:%S.") + f"{moment.microsecond:06d}0Z"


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
    imported_label = str(deluge.get("tvImportedCategory") or "").strip()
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
        deluge_imported_label=imported_label,
        sonarr_db=database,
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

    def history_for_download(self, download_id: str, event_type: int) -> list[dict]:
        # Sonarr stores the hash in uppercase and matches the filter exactly.
        # Deluge reports the same hash in lowercase.
        candidates: list[str] = []
        for value in (download_id, download_id.upper(), download_id.lower()):
            if value and value not in candidates:
                candidates.append(value)
        for candidate in candidates:
            records = self._history_pages(candidate, event_type)
            if records:
                return records
        return []

    def _history_pages(self, download_id: str, event_type: int) -> list[dict]:
        records: list[dict] = []
        page = 1
        while page <= 20:
            payload = self._request(
                "GET",
                "/api/v3/history",
                {
                    "page": page,
                    "pageSize": 50,
                    "downloadId": download_id,
                    "eventType": event_type,
                },
            )
            batch = list(payload.get("records") or [])
            records.extend(batch)
            total = int(payload.get("totalRecords") or 0)
            if not batch or page * 50 >= total:
                return records
            page += 1
        return records

    def delete_episode_file(self, file_id: int) -> bool:
        try:
            self._request("DELETE", f"/api/v3/episodefile/{file_id}")
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                return False
            raise
        return True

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


def send_ntfy(settings: Settings, release_name: str, verdict: str, imported: bool = False) -> None:
    message = ntfy_message(release_name, verdict, imported)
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


def describe_target(
    name: str,
    info_hash: str,
    target: dict,
    others: list[dict],
    verdict: str = "remove",
    share_line: str = "",
) -> str:
    if verdict == "remove-share":
        lines = [f"exe share: {name}"]
        if share_line:
            lines.append(share_line)
    else:
        lines = [f"single exe: {name}"]
    lines.extend(
        [
            f"hash: {info_hash}",
            f"queue id: {target.get('id')} title: {target.get('title')}",
            "action: remove from Deluge with data, blocklist this download, do not search",
        ]
    )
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
    file_paths: list[str],
    verdict: str,
    share_line: str,
    label: str,
    dry_run: bool,
) -> str:
    records = sonarr.queue()
    target = removal_target(records, info_hash)
    on_imported_label = bool(settings.deluge_imported_label) and label == settings.deluge_imported_label
    if target is None and on_imported_label:
        return _handle_imported_torrent(
            settings=settings,
            deluge=deluge,
            sonarr=sonarr,
            torrent_id=torrent_id,
            name=name,
            info_hash=info_hash,
            save_path=save_path,
            file_path=file_path,
            file_paths=file_paths,
            verdict=verdict,
            share_line=share_line,
            dry_run=dry_run,
        )
    if target is None:
        if not dry_run:
            # Stop it seeding while Sonarr's queue catches up. Do not delete yet:
            # without the queue item, Sonarr cannot blocklist this download
            # without searching for a replacement.
            deluge.pause(torrent_id)
        return f"waiting for Sonarr queue: {name} hash {info_hash}"

    summary = describe_target(
        name,
        info_hash,
        target,
        _other_series_rows(records, target),
        verdict,
        share_line,
    )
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

    if verdict == "remove-share":
        _delete_share_leftovers(save_path, file_paths)
    else:
        for candidate in _leftover_candidates(save_path, file_path, str(target.get("outputPath") or "")):
            if candidate.is_file():
                LOG.info("deleting leftover file %s", candidate)
                _delete_leftover_exe(candidate)

    imported_files: list[tuple[int, str]] = []
    if on_imported_label:
        imported_files = imported_episode_files(
            sonarr.history_for_download(canonical_id, HISTORY_IMPORTED),
            canonical_id,
        )
        for file_id, imported_path in imported_files:
            LOG.info("deleting imported episode %s", imported_path or file_id)
            sonarr.delete_episode_file(file_id)

    send_ntfy(settings, name, verdict, imported=bool(imported_files))
    return "removed\n" + summary


def _handle_imported_torrent(
    *,
    settings: Settings,
    deluge: Deluge,
    sonarr: Sonarr,
    torrent_id: str,
    name: str,
    info_hash: str,
    save_path: str,
    file_path: str,
    file_paths: list[str],
    verdict: str,
    share_line: str,
    dry_run: bool,
) -> str:
    """A match already moved to Sonarr's post-import label.

    The queue item is gone. Marking that history row failed would start a
    search, so the blocklist row is written directly and no search is started.
    """
    grabs = sonarr.history_for_download(info_hash, HISTORY_GRABBED)
    imported = imported_episode_files(sonarr.history_for_download(info_hash, HISTORY_IMPORTED), info_hash)
    row = blocklist_from_grab(grabs, info_hash, datetime.now(timezone.utc))
    summary = describe_imported(name, info_hash, verdict, share_line, imported)
    if row is None:
        raise RuntimeError(f"No Sonarr grab history for {name}; left the imported episode in place")
    if dry_run:
        return "dry-run\n" + summary

    LOG.info("blocklisting %s without a new search", name)
    add_blocklist_row(settings.sonarr_db, row)
    if not blocklist_has_hash(settings.sonarr_db, row["series_id"], row["info_hash"]):
        raise RuntimeError(f"Sonarr blocklist does not contain {name}")

    for file_id, imported_path in imported:
        LOG.info("deleting imported episode %s", imported_path or file_id)
        sonarr.delete_episode_file(file_id)

    if deluge.has_torrent(torrent_id):
        LOG.info("removing %s from Deluge with data", name)
        deluge.remove(torrent_id)
    if deluge.has_torrent(torrent_id):
        raise RuntimeError(f"Deluge still has {name} after removal")

    if verdict == "remove-share":
        _delete_share_leftovers(save_path, file_paths)
    else:
        for candidate in _leftover_candidates(save_path, file_path, ""):
            if candidate.is_file():
                LOG.info("deleting leftover file %s", candidate)
                _delete_leftover_exe(candidate)

    send_ntfy(settings, name, verdict, imported=bool(imported))
    return "removed\n" + summary


def describe_imported(
    name: str,
    info_hash: str,
    verdict: str,
    share_line: str,
    imported: list[tuple[int, str]],
) -> str:
    if verdict == "remove-share":
        lines = [f"exe share: {name}"]
        if share_line:
            lines.append(share_line)
    else:
        lines = [f"single exe: {name}"]
    lines.extend(
        [
            f"hash: {info_hash}",
            "label: post-import",
            "action: blocklist this download without a search, remove from Deluge with data, delete the imported episode",
        ]
    )
    if imported:
        lines.append("imported episode:")
        for file_id, path in imported:
            lines.append(f"  file {file_id}: {path}")
    else:
        lines.append("no imported episode file in Sonarr history")
    return "\n".join(lines)


def add_blocklist_row(database: Path, row: dict) -> None:
    connection = sqlite3.connect(database, timeout=30)
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            """
            select Id from Blocklist
            where SeriesId = ? and TorrentInfoHash = ? collate nocase
            """,
            (row["series_id"], row["info_hash"]),
        ).fetchone()
        if existing is None:
            connection.execute(
                """
                insert into Blocklist (
                    SeriesId, EpisodeIds, SourceTitle, Quality, Date, PublishedDate,
                    Size, Protocol, Indexer, Message, TorrentInfoHash, Languages,
                    IndexerFlags, ReleaseType
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["series_id"],
                    row["episode_ids"],
                    row["source_title"],
                    row["quality"],
                    row["date"],
                    row["published"],
                    row["size"],
                    row["protocol"],
                    row["indexer"],
                    row["message"],
                    row["info_hash"],
                    row["languages"],
                    row["indexer_flags"],
                    row["release_type"],
                ),
            )
        connection.commit()
    finally:
        connection.close()


def blocklist_has_hash(database: Path, series_id: int, info_hash: str) -> bool:
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=10)
    try:
        found = connection.execute(
            """
            select Id from Blocklist
            where SeriesId = ? and TorrentInfoHash = ? collate nocase
            """,
            (series_id, info_hash),
        ).fetchone()
    finally:
        connection.close()
    return found is not None


def _delete_share_leftovers(save_path: str, file_paths: list[str]) -> None:
    """Delete the torrent's own folder after Deluge is already gone.

    Files that sit directly in the shared download directory are removed one
    by one. The shared directory itself is never removed.
    """
    folder = torrent_folder(save_path, file_paths)
    if folder is not None:
        if folder.exists():
            LOG.info("deleting leftover torrent folder %s", folder)
            _delete_torrent_folder(folder, save_path)
        return
    _delete_listed_files(save_path, file_paths)


def _leftover_candidates(save_path: str, file_path: str, output_path: str) -> list[Path]:
    found: list[Path] = []
    if output_path and _is_exe_name(output_path):
        found.append(Path(output_path))
    relative = _leftover_path(save_path, file_path)
    if relative is not None and relative not in found:
        found.append(relative)
    return found


def torrent_folder(save_path: str, file_paths: list[str]) -> Path | None:
    """The single directory under save_path that holds every file, if there is one."""
    if not save_path or not file_paths:
        return None
    root = Path(save_path).resolve()
    top_names: list[str] = []
    for file_path in file_paths:
        candidate = _leftover_path(save_path, file_path)
        if candidate is None:
            return None
        try:
            relative = candidate.resolve().relative_to(root)
        except (OSError, ValueError):
            return None
        if len(relative.parts) < 2:
            return None
        top_names.append(relative.parts[0])
    if len(set(top_names)) != 1:
        return None
    folder = root / top_names[0]
    if folder.parent != root:
        return None
    return folder


def _delete_torrent_folder(folder: Path, save_path: str) -> None:
    root = Path(save_path).resolve()
    if not folder.exists():
        return
    if folder.is_symlink() or not folder.is_dir():
        raise RuntimeError(f"Refusing to delete leftover that is not a real directory: {folder}")
    target = folder.resolve()
    if target == root or target.parent != root:
        raise RuntimeError(f"Refusing to delete leftover outside the torrent folder: {folder}")
    for path in folder.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"Refusing to delete torrent folder that contains a symlink: {path}")
        resolved = path.resolve()
        if resolved != target and root not in resolved.parents:
            raise RuntimeError(f"Refusing to delete path outside the torrent folder: {path}")
    shutil.rmtree(target)


def _delete_listed_files(save_path: str, file_paths: list[str]) -> None:
    root = Path(save_path).resolve()
    for file_path in file_paths:
        candidate = _leftover_path(save_path, file_path)
        if candidate is None or not candidate.exists():
            continue
        if candidate.is_symlink() or not candidate.is_file():
            raise RuntimeError(f"Refusing to delete leftover that is not a real file: {candidate}")
        resolved = candidate.resolve()
        if root not in resolved.parents:
            raise RuntimeError(f"Refusing to delete leftover outside the download directory: {candidate}")
        LOG.info("deleting leftover file %s", resolved)
        resolved.unlink()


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
    torrents: dict[str, dict] = {}
    for label in watched_labels(settings.deluge_label, settings.deluge_imported_label):
        for torrent_id, info in deluge.torrents(label).items():
            torrents[str(torrent_id)] = info
    failures = 0
    single = 0
    share = 0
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
        share_line = ""
        if verdict == "remove-share":
            share += 1
            chosen = qualifying_exe(files)
            file_path = chosen[0] if chosen is not None else ""
            if chosen is not None:
                share_line = (
                    f"exe is {format_share(chosen[1], chosen[2])} of the torrent ({chosen[0]})"
                )
        else:
            single += 1
            file_path = str(files[0].get("path") or "")
        file_paths = [str(entry.get("path") or "") for entry in files]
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
                file_paths=file_paths,
                verdict=verdict,
                share_line=share_line,
                label=str(info.get("label") or ""),
                dry_run=dry_run,
            )
        except Exception:
            LOG.exception("failed to handle %s", name)
            failures += 1
            continue
        LOG.info("%s", report)
    summary = (len(torrents), kept, waiting, single, share, failures)
    if not last_summary or last_summary[0] != summary:
        LOG.info(
            "pass complete: %s torrents, %s keep, %s waiting for files, "
            "%s single exe, %s exe share, %s failures",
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
    parser = argparse.ArgumentParser(
        description="Remove single-exe torrents, and torrents that are at least 75% one .exe."
    )
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--interval", type=float, default=5 * 60)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--version", action="version", version=VERSION)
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

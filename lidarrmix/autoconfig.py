"""AutoConfig: applies recommended Lidarr settings once at startup."""
from __future__ import annotations

import logging
import os

from .runner import Context, Service, main as run_service

log = logging.getLogger("AutoConfig")

BIN = os.environ.get("LIDARRMIX_BIN", "/opt/lidarrmix/bin")

# Lidarr "Connect" custom scripts: name -> (executable, older names that get migrated)
CUSTOM_SCRIPTS = {
    "MediaServerNotify": ("lidarrmix-mediaservernotify", ("PlexNotify", "PlexNotify.bash")),
    "LyricExtractor": ("lidarrmix-lyricextractor", ("LyricExtractor.bash",)),
    "ArtworkExtractor": ("lidarrmix-artworkextractor", ("ArtworkExtractor.bash",)),
    "BeetsTagger": ("lidarrmix-beetstagger", ("BeetsTagger.bash",)),
}

MEDIA_MANAGEMENT = {
    "autoUnmonitorPreviouslyDownloadedTracks": False, "recycleBin": "", "recycleBinCleanupDays": 7,
    "downloadPropersAndRepacks": "preferAndUpgrade", "createEmptyArtistFolders": False,
    "deleteEmptyFolders": True, "fileDate": "albumReleaseDate", "watchLibraryForChanges": False,
    "rescanAfterRefresh": "always", "allowFingerprinting": "newFiles", "setPermissionsLinux": False,
    "chmodFolder": "777", "chownGroup": "", "skipFreeSpaceCheckWhenImporting": False,
    "minimumFreeSpaceWhenImporting": 100, "copyUsingHardlinks": True, "importExtraFiles": True,
    "extraFileExtensions": "jpg,png,lrc", "id": 1,
}
METADATA_CONSUMER = {
    "enable": True, "name": "Kodi (XBMC) / Emby",
    "fields": [{"name": "artistMetadata", "value": True}, {"name": "albumMetadata", "value": True},
               {"name": "artistImages", "value": True}, {"name": "albumImages", "value": True}],
    "implementationName": "Kodi (XBMC) / Emby", "implementation": "XbmcMetadata",
    "configContract": "XbmcMetadataSettings", "tags": [], "id": 1,
}
METADATA_PROVIDER = {"metadataSource": "", "writeAudioTags": "newFiles", "scrubAudioTags": False, "id": 1}
UI = {
    "firstDayOfWeek": 0, "calendarWeekColumnHeader": "ddd M/D", "shortDateFormat": "MMM D YYYY",
    "longDateFormat": "dddd, MMMM D YYYY", "timeFormat": "h(:mm)a", "showRelativeDates": True,
    "enableColorImpairedMode": True, "uiLanguage": 1, "expandAlbumByDefault": True,
    "expandSingleByDefault": True, "expandEPByDefault": True, "expandBroadcastByDefault": True,
    "expandOtherByDefault": True, "theme": "auto", "id": 1,
}


def _types(names, allowed):
    return [{"albumType": {"id": i, "name": n}, "allowed": allowed.get(n, True)} for i, n in names]


METADATA_PROFILE = {
    "name": "Standard",
    "primaryAlbumTypes": _types([(2, "Single"), (4, "Other"), (1, "EP"), (3, "Broadcast"), (0, "Album")], {}),
    "secondaryAlbumTypes": _types(
        [(0, "Studio"), (3, "Spokenword"), (2, "Soundtrack"), (7, "Remix"), (9, "Mixtape/Street"), (6, "Live"),
         (4, "Interview"), (8, "DJ-mix"), (10, "Demo"), (1, "Compilation")],
        {"Live": False, "Interview": False}),
    "releaseStatuses": [
        {"releaseStatus": {"id": 3, "name": "Pseudo-Release"}, "allowed": False},
        {"releaseStatus": {"id": 1, "name": "Promotion"}, "allowed": False},
        {"releaseStatus": {"id": 0, "name": "Official"}, "allowed": True},
        {"releaseStatus": {"id": 2, "name": "Bootleg"}, "allowed": False}],
    "id": 1,
}
_TRACK_FORMAT = ("{Artist CleanName} - {Album Type} - {Release Year} - {Album CleanTitle}/"
                 "{medium:00}{track:00} - {Track CleanTitle}")
NAMING = {
    "renameTracks": True, "replaceIllegalCharacters": True, "standardTrackFormat": _TRACK_FORMAT,
    "multiDiscTrackFormat": _TRACK_FORMAT, "artistFolderFormat": "{Artist CleanName}{ (Artist Disambiguation)}",
    "includeArtistName": False, "includeAlbumTitle": False, "includeQuality": False, "replaceSpaces": False,
    "id": 1,
}


def _script_notification(name: str, path: str) -> dict:
    return {
        "onGrab": False, "onReleaseImport": True, "onUpgrade": True, "onRename": True,
        "onHealthIssue": False, "onDownloadFailure": False, "onImportFailure": False,
        "onTrackRetag": False, "onApplicationUpdate": False, "includeHealthWarnings": False,
        "name": name, "fields": [{"name": "path", "value": path}, {"name": "arguments"}],
        "implementationName": "Custom Script", "implementation": "CustomScript",
        "configContract": "CustomScriptSettings", "tags": [],
    }


def configure_custom_scripts(ctx: Context) -> None:
    lidarr = ctx.lidarr
    existing = lidarr.get("/notification") or []
    for name, (exe, old_names) in CUSTOM_SCRIPTS.items():
        path = f"{BIN}/{exe}"
        if not os.path.isfile(path):
            log.warning("%s not found at %s, skipping", name, path)
            continue
        match = next((n for n in existing if n.get("name") in (name, *old_names)), None)
        if match is None:
            log.info("Adding custom script %s (%s)", name, path)
            if not ctx.dry_run:
                lidarr.post("/notification", _script_notification(name, path))
            ctx.stats.inc("scripts_added")
            continue
        current = next((f.get("value") for f in match.get("fields", []) if f.get("name") == "path"), None)
        if current == path and match.get("name") == name:
            log.info("Custom script %s already configured", name)
            continue
        log.info("Updating custom script %s: %s -> %s", match.get("name"), current, path)
        if not ctx.dry_run:
            for f in match.get("fields", []):
                if f.get("name") == "path":
                    f["value"] = path
            match["name"] = name
            lidarr.put(f"/notification/{match['id']}", match)
        ctx.stats.inc("scripts_updated")


def run(ctx: Context) -> None:
    s, lidarr = ctx.settings, ctx.lidarr
    # Unset options mean "apply" (as before); explicit "false" skips them.
    steps = [
        ("configureMediaManagement", "media management settings", "/config/mediamanagement", MEDIA_MANAGEMENT),
        ("configureMetadataConsumerSettings", "metadata consumer (Kodi/Emby)", "/metadata/1", METADATA_CONSUMER),
        ("configureMetadataProviderSettings", "metadata provider settings", "/config/metadataProvider",
         METADATA_PROVIDER),
        ("configureLidarrUiSettings", "UI settings", "/config/ui", UI),
        ("configureMetadataProfileSettings", "'Standard' metadata profile", "/metadataprofile/1", METADATA_PROFILE),
        ("configureTrackNamingSettings", "track naming", "/config/naming", NAMING),
    ]
    for key, label, path, body in steps:
        if not s.bool(key, True):
            log.debug("Skipping %s (%s=false)", label, key)
            continue
        log.info("Configuring %s", label)
        if not ctx.dry_run:
            try:
                lidarr.put(path, body)
                ctx.stats.inc("applied")
            except Exception as e:
                log.error("Failed to configure %s: %s", label, e)
                ctx.stats.inc("errors")
    if s.bool("configureCustomScripts", True):
        configure_custom_scripts(ctx)


SERVICE = Service(
    name="AutoConfig",
    run=run,
    enabled=lambda s: s.bool("enableAutoConfig"),
    disabled_hint='Set enableAutoConfig="true"',
    interval_key=None,
)


def main(argv=None) -> None:
    run_service(SERVICE, argv)


if __name__ == "__main__":
    main()

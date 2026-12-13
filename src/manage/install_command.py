import json
import os

from .exceptions import (
    ArgumentError,
    AutomaticInstallDisabledError,
    HashMismatchError,
    FilesInUseError,
    NoInstallFoundError,
    InvalidInstallError,
)
from .fsutils import ensure_tree, rmtree, unlink
from .indexutils import Index
from .logging import CONSOLE_MAX_WIDTH, LOGGER, ProgressPrinter, VERBOSE
from .pathutils import Path, PurePath
from .tagutils import install_matches_any, tag_or_range
from .urlutils import (
    sanitise_url,
    urlretrieve as _urlretrieve,
    IndexDownloader,
)


def _multihash(file, hashes):
    import hashlib
    LOGGER.debug("Calculating hashes: %s", ", ".join(hashes))
    hashers = [(hashlib.new(k), k, v) for k, v in hashes.items()]

    for chunk in iter(lambda: file.read(1024 * 1024), b""):
        for h in hashers:
            h[0].update(chunk)

    for h, alg, expect in hashers:
        actual = h.hexdigest().casefold()
        expect = expect.casefold()
        if expect and actual != expect:
            raise HashMismatchError(f"Hash mismatch: {alg}:{actual} (expected {expect})")
        else:
            LOGGER.debug("%s digest: %s (matched)", alg, actual)


def _package_path(value, field):
    if not isinstance(value, str) or not value:
        raise InvalidInstallError(f"Package metadata has an invalid {field} path.")
    path = value.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if path.startswith("/") or ":" in path:
        raise InvalidInstallError(f"Package metadata has an unsafe {field} path.")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise InvalidInstallError(f"Package metadata has an unsafe {field} path.")
    return "/".join(parts)


def _read_install_from_package(package, source_url):
    import hashlib
    import zipfile

    try:
        with zipfile.ZipFile(package, "r") as zf:
            metadata = [i for i in zf.infolist() if i.filename == "__install__.json"]
            if len(metadata) != 1 or metadata[0].is_dir():
                raise InvalidInstallError(
                    "Package must contain exactly one __install__.json at its root."
                )
            with zf.open(metadata[0]) as f:
                raw_install = json.load(f)

            try:
                install = Index(source_url, {"versions": [raw_install]}).versions[0]
            except Exception as ex:
                raise InvalidInstallError(f"Invalid package installation metadata: {ex}") from ex

            required = (
                "id", "sort-version", "company", "tag", "install-for",
                "run-for", "display-name", "executable", "url",
            )
            missing = [k for k in required if k not in install]
            if missing:
                raise InvalidInstallError(
                    "Package metadata is missing required fields: " + ", ".join(missing)
                )
            install_id = install["id"]
            device_name = install_id.split(".", 1)[0].casefold() if isinstance(install_id, str) else ""
            if (not isinstance(install_id, str) or not install_id
                    or install_id in (".", "..")
                    or install_id[-1:] in (".", " ")
                    or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in install_id)
                    or device_name in {"con", "prn", "aux", "nul"}
                    or (len(device_name) == 4
                        and device_name[:3] in {"com", "lpt"}
                        and device_name[3] in "123456789")):
                raise InvalidInstallError("Package metadata contains an unsafe install ID.")
            if not install["company"] or not install["tag"] or not install["display-name"]:
                raise InvalidInstallError(
                    "Package metadata has an empty company, tag, or display-name."
                )
            if not install["install-for"] or not install["run-for"]:
                raise InvalidInstallError(
                    "Package metadata must provide non-empty install-for and run-for lists."
                )
            if any(not entry.get("tag") or not entry.get("target") for entry in install["run-for"]):
                raise InvalidInstallError(
                    "Package metadata contains an incomplete run-for entry."
                )
            if any(not tag for tag in install["install-for"]):
                raise InvalidInstallError("Package metadata contains an empty install-for tag.")
            if "hash" in install:
                if not install["hash"]:
                    raise InvalidInstallError("Package metadata contains an empty hash list.")
                for algorithm, digest in install["hash"].items():
                    try:
                        digest_size = hashlib.new(algorithm).digest_size
                    except (TypeError, ValueError) as ex:
                        raise InvalidInstallError(
                            f"Package metadata uses an unsupported hash algorithm: {algorithm}"
                        ) from ex
                    expected_length = digest_size * 2
                    if (not digest_size or not isinstance(digest, str) or len(digest) != expected_length
                            or any(c not in "0123456789abcdefABCDEF" for c in digest)):
                        raise InvalidInstallError(
                            f"Package metadata contains an invalid {algorithm} digest."
                        )

            members = {}
            for entry in zf.infolist():
                name = entry.filename.replace("\\", "/")
                while name.startswith("./"):
                    name = name[2:]
                if name and not entry.is_dir():
                    members.setdefault(name.casefold(), []).append(name)
    except InvalidInstallError:
        raise
    except (OSError, EOFError, ValueError, zipfile.BadZipFile, RuntimeError) as ex:
        raise InvalidInstallError(f"Unable to read package or its metadata: {ex}") from ex

    def require_member(value, field):
        path = _package_path(value, field)
        if len(members.get(path.casefold(), ())) != 1:
            raise InvalidInstallError(
                f"Package metadata {field} does not identify exactly one package file: {value}"
            )

    require_member(install["executable"], "executable")
    for entry in install["run-for"]:
        require_member(entry["target"], "run-for target")
    for entry in install.get("alias", ()):
        alias_name = entry.get("name")
        if (not isinstance(alias_name, str) or not alias_name
                or alias_name in (".", "..")
                or alias_name[-1:] in (".", " ")
                or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in alias_name)):
            raise InvalidInstallError("Package metadata contains an unsafe alias name.")
        require_member(entry["target"], "alias target")

    return install


def _download_direct_file(cmd, source, dest, *, on_progress=None):
    from .urlutils import extract_url_auth

    def find_credentials(url):
        credentials = extract_url_auth(url)
        if credentials:
            return credentials
        if cmd.username:
            return cmd.username, cmd.password or ""
        return None

    ensure_tree(dest)
    LOGGER.debug("Downloading direct package input from %s", sanitise_url(source))
    try:
        _urlretrieve(
            source,
            dest,
            on_progress=on_progress,
            on_auth_request=find_credentials,
            on_cancel=lambda: cmd.ask_yn("Abort download?"),
            proxy_info=cmd,
        )
    except Exception as ex:
        LOGGER.error("Unable to access %s at %s: %s",
                     "catalog" if dest.suffix == ".cat" else "package",
                     sanitise_url(source), ex)
        raise
    return dest


def _expand_versions_by_tag(versions):
    for v in versions:
        if isinstance(v["tag"], str):
            yield v
        else:
            for t in v["tag"]:
                yield {**v, "tag": t}


def select_package(index_downloader, tag, platform=None, *, by_id=False, allow_pre=True):
    """Finds suitable package from index.json that looks like:
    {"versions": [
      {"id": ..., "company": ..., "tag": ..., "url": ..., "hash": {"sha256": hexdigest}},
      ...
    ]}
    tag may be a list of tags that are allowed to match exactly.
    """

    LOGGER.debug("Selecting package with tag=%s and platform=%s", tag, platform)
    first_exc = None
    for index in index_downloader:
        try:
            if by_id:
                for v in index.versions:
                    if not allow_pre and v["sort-version"].is_prerelease:
                        continue
                    if v["id"].casefold() == tag.casefold():
                        return v
                raise LookupError("Could not find a runtime matching '{}' at '{}'".format(
                    tag, sanitise_url(index.source_url)
                ))
            if platform:
                try:
                    v = index.find_to_install(tag + platform)
                except LookupError:
                    pass
                else:
                    if allow_pre or not v["sort-version"].is_prerelease:
                        return v
            v = index.find_to_install(tag)
            if v["sort-version"].is_prerelease and not allow_pre:
                raise LookupError("Found '{}' matching '{}' but excluded "
                                  "because we are now allowing prereleases.".format(
                                  v["display-name"], tag))
            return v
        except LookupError as ex:
            LOGGER.debug("Potential error: %s", ex)
            if not first_exc:
                first_exc = ex

    if first_exc:
        raise first_exc

    assert False, "unreachable code"
    raise RuntimeError("End of select_package reached")


def download_package(cmd, install, dest, cache, *, on_progress=None, urlretrieve=_urlretrieve):
    LOGGER.debug("Starting download package %s to %s", sanitise_url(install["url"]), dest)

    if not cmd.force and dest.is_file():
        LOGGER.verbose("Download was found in the cache. (Pass --force to ignore cached downloads.)")
        try:
            validate_package(install, dest, delete=False)
        except HashMismatchError:
            LOGGER.info("Cached file could not be verified. Downloading it again.")
        else:
            LOGGER.debug("Download skipped because %s already exists", dest)
            return dest

    if cmd.bundled_dir:
        bundled = cmd.bundled_dir / dest.name
        if bundled.is_file():
            try:
                validate_package(install, bundled, delete=False)
            except HashMismatchError:
                LOGGER.debug("Bundled file at %s did not match expected hash.", bundled)
            else:
                LOGGER.verbose("Using bundled file at %s", bundled)
                return bundled

    unlink(dest, "Removing old download is taking some time. " +
                 "Please continue to wait, or press Ctrl+C to abort.")

    def _find_creds(url):
        from .urlutils import extract_url_auth, unsanitise_url
        LOGGER.verbose("Finding credentials for %s.", url)
        auth = extract_url_auth(unsanitise_url(url, [cmd.source]))
        if auth:
            LOGGER.debug("Found credentials in URL or configured source.")
            return auth
        auth = cmd.username, (cmd.password or "")
        if auth[0]:
            LOGGER.debug("Found credentials in environment.")
            return auth
        return None

    ensure_tree(dest)
    urlretrieve(
        install["url"],
        dest,
        on_progress=on_progress,
        on_auth_request=_find_creds,
        on_cancel=lambda: cmd.ask_yn("Abort download?"),
        proxy_info=cmd,
    )
    LOGGER.debug("Downloaded to %s", dest)
    return dest


def validate_package(install, dest, *, delete=True):
    if "hash" in install:
        LOGGER.debug("Starting hash validation of %s", dest)


        try:
            with open(dest, "rb") as f:
                _multihash(f, install["hash"])
        except HashMismatchError as ex:
            if not delete:
                raise
            unlink(dest, "Deleting downloaded files is taking some time. " +
                         "Please continue to wait, or press Ctrl+C to abort.")
            raise HashMismatchError() from ex
    else:
        LOGGER.debug("Skipping hash validation of %s because there is no hash "
                     "listed in the install data.", dest)


def extract_package(package, prefix, calculate_dest=Path, *, on_progress=None, repair=False):
    import shutil
    import zipfile

    LOGGER.debug("Starting extract of %s to %s", package, prefix)

    if not on_progress:
        def on_progress(*_): pass

    if package.match("*.nupkg"):
        def _calc(prefix, filename, calculate_dest=calculate_dest):
            if not filename.startswith("tools/"):
                return None
            return calculate_dest(prefix, *PurePath(filename).parts[1:])
        calculate_dest = _calc

    # TODO: Optimise/parallelise extract

    warn_out_of_prefix = []
    warn_overwrite = []
    with zipfile.ZipFile(package, "r") as zf:
        items = list(zf.infolist())
        total = len(items) if on_progress else 0
        for i, member in enumerate(items):
            on_progress((i * 100) // total)
            member_path = member.filename.replace("/", "\\")
            drive, root, _ = os.path.splitroot(member_path)
            if drive or root or ":" in member_path:
                warn_out_of_prefix.append(member.filename)
                continue
            dest = calculate_dest(prefix, member.filename)
            if not dest:
                continue
            try:
                dest.relative_to(prefix)
            except ValueError:
                warn_out_of_prefix.append(dest)
                continue
            if repair:
                unlink(dest, "Deleting an existing file is taking some time. " +
                             "Please ensure Python is not running, and continue to wait " +
                             "or press Ctrl+C to abort (which will leave your install corrupted).")
            elif dest.exists():
                warn_overwrite.append(dest)
                continue
            ensure_tree(dest)
            with zf.open(member) as source, open(dest, "wb") as f:
                shutil.copyfileobj(source, f, length=10 * 1024 * 1024)
    on_progress(100)

    if warn_out_of_prefix:
        on_progress(None)
        LOGGER.warn("**********************************************************************")
        LOGGER.warn("Package attempted to extract outside of its prefix, but was prevented.")
        LOGGER.warn("THIS PACKAGE MAY BE MALICIOUS. Take care before using it, or uninstall")
        LOGGER.warn("it immediately.")
        LOGGER.warn("**********************************************************************")
        for dest in warn_out_of_prefix:
            LOGGER.debug("Attempted to create: %s", dest)
    if warn_overwrite:
        on_progress(None)
        LOGGER.warn("**********************************************************************")
        LOGGER.warn("Package attempted to overwrite existing item, but was prevented.")
        LOGGER.warn("THIS PACKAGE MAY BE MALICIOUS OR CORRUPT. Take care before using it,")
        LOGGER.warn("and report this issue to the provider.")
        LOGGER.warn("**********************************************************************")
        for dest in warn_overwrite:
            LOGGER.debug("Attempted to overwrite: %s", dest)


def _create_shortcut_pep514(cmd, install, shortcut):
    try:
        from .pep514utils import update_registry
        root = cmd.pep514_root
    except (ImportError, AttributeError):
        LOGGER.debug("Skipping PEP 514 creation.", exc_info=True)
        return
    update_registry(root, install, shortcut, cmd.tags)


def _cleanup_shortcut_pep514(cmd, install_shortcut_pairs):
    try:
        from .pep514utils import cleanup_registry
        root = cmd.pep514_root
    except (ImportError, AttributeError):
        LOGGER.debug("Skipping PEP 514 cleanup.", exc_info=True)
        return
    cleanup_registry(root, {s["Key"] for i, s in install_shortcut_pairs}, getattr(cmd, "tags", None))


def _create_start_shortcut(cmd, install, shortcut):
    try:
        from .startutils import create_one
        root = cmd.start_folder
    except (ImportError, AttributeError):
        LOGGER.debug("Skipping Start shortcut creation.", exc_info=True)
        return
    create_one(root, install, shortcut, cmd.tags)


def _cleanup_start_shortcut(cmd, install_shortcut_pairs):
    try:
        from .startutils import cleanup
        root = cmd.start_folder
    except (ImportError, AttributeError):
        LOGGER.debug("Skipping Start shortcut cleanup.", exc_info=True)
        return
    cleanup(root, [s for i, s in install_shortcut_pairs], getattr(cmd, "tags", None))


def _create_arp_entry(cmd, install, shortcut):
    # ARP = Add/Remove Programs
    try:
        from .arputils import create_one
    except ImportError:
        LOGGER.debug("Skipping ARP entry creation.", exc_info=True)
        return
    create_one(install, shortcut, getattr(cmd, "tags", None))


def _cleanup_arp_entries(cmd, install_shortcut_pairs):
    try:
        from .arputils import cleanup
    except ImportError:
        LOGGER.debug("Skipping ARP entry cleanup.", exc_info=True)
        return
    cleanup([i for i, s in install_shortcut_pairs], getattr(cmd, "tags", None))


SHORTCUT_HANDLERS = {
    "pep514": (_create_shortcut_pep514, _cleanup_shortcut_pep514),
    "start": (_create_start_shortcut, _cleanup_start_shortcut),
    "uninstall": (_create_arp_entry, _cleanup_arp_entries),
    # We want to catch these, but not handle them as regular shortcuts.
    "site-dirs": (None, None),
}


def update_all_shortcuts(cmd, *, _aliasutils=None):
    LOGGER.debug("Updating global shortcuts")
    installs = list(cmd.get_installs())
    # get_installs() keeps precedence order and only flags the overridden
    # default, so move it front for first-match-wins alias creation.
    # Kept here instead of get_installs() to preserve `py list` order.
    for n, i in enumerate(installs):
        if i.get("default"):
            if n:
                installs.insert(0, installs.pop(n))
            break
    shortcut_written = {}

    if cmd.global_dir:
        if not _aliasutils:
            from . import aliasutils as _aliasutils
        aliases = []
        for i in installs:
            try:
                aliases.extend(_aliasutils.calculate_aliases(cmd, i))
            except LookupError:
                LOGGER.warn("Failed to process aliases for %s.", i.get("display-name", i["id"]))
                LOGGER.debug("TRACEBACK", exc_info=True)
        _aliasutils.create_aliases(cmd, aliases, allow_link=getattr(cmd, "hard_link_entrypoints", True))
        _aliasutils.cleanup_aliases(cmd, preserve=aliases)

    for i in installs:
        for s in i.get("shortcuts", ()):
            if cmd.enable_shortcut_kinds and s["kind"] not in cmd.enable_shortcut_kinds:
                continue
            if cmd.disable_shortcut_kinds and s["kind"] in cmd.disable_shortcut_kinds:
                continue
            try:
                create, cleanup = SHORTCUT_HANDLERS[s["kind"]]
            except LookupError:
                LOGGER.warn("Skipping invalid shortcut for '%s'", i["id"])
                LOGGER.debug("shortcut: %s", s)
            else:
                if create:
                    create(cmd, i, s)
                    shortcut_written.setdefault(s["kind"], []).append((i, s))

    for k, (_, cleanup) in SHORTCUT_HANDLERS.items():
        if cleanup:
            cleanup(cmd, shortcut_written.get(k, []))


def print_cli_shortcuts(cmd):
    if cmd.global_dir and cmd.global_dir.is_dir() and any(cmd.global_dir.glob("*.exe")):
        try:
            if not any(cmd.global_dir.match(p) for p in os.getenv("PATH", "").split(os.pathsep) if p):
                LOGGER.info("")
                LOGGER.info("!B!Global shortcuts directory is not on PATH. " +
                            "Add it for easy access to global Python aliases.!W!")
                LOGGER.info("!B!Directory to add: !Y!%s!W!", cmd.global_dir)
                LOGGER.info("")
                return
        except Exception:
            LOGGER.debug("Failed to display PATH warning", exc_info=True)
            return

    from .installs import get_install_alias_names
    installs = cmd.get_installs()
    tags = getattr(cmd, "tags", None)
    seen = {"python.exe".casefold()}
    verbose = LOGGER.would_log_to_console(VERBOSE)
    for i in installs:
        # We need to pre-filter aliases before getting the nice names.
        aliases = [a for a in i.get("alias", ()) if a["name"].casefold() not in seen]
        seen.update(n["name"].casefold() for n in aliases)
        if not verbose:
            if i.get("default"):
                LOGGER.debug("%s will be launched by !G!python.exe!W!", i["display-name"])
            names = get_install_alias_names(aliases, windowed=True, default_platform=cmd.default_platform)
            LOGGER.debug("%s will be launched by %s", i["display-name"], ", ".join(names))

        if not install_matches_any(i, tags):
            continue

        names = get_install_alias_names(aliases, windowed=False, default_platform=cmd.default_platform)
        if i.get("default") and names:
            LOGGER.info("%s will be launched by !G!python.exe!W! and also %s",
                        i["display-name"], ", ".join(names))
        elif i.get("default"):
            LOGGER.info("%s will be launched by !G!python.exe!W!.", i["display-name"])
        elif names:
            LOGGER.info("%s will be launched by %s",
                        i["display-name"], ", ".join(names))
        else:
            LOGGER.info("Installed %s to %s", i["display-name"], i["prefix"])


def _same_install(i, j):
    return i["id"] == j["id"] and i["sort-version"] == j["sort-version"]


def _select_existing_install(cmd, install, installed, tag=None):
    existing = [i for i in (installed or ()) if i["id"].casefold() == install["id"].casefold()]
    if not existing:
        return install

    current = existing[0]
    if cmd.force:
        LOGGER.warn("Overwriting existing %s install because of --force.", current["display-name"])
        return install

    if cmd.repair:
        return current

    if cmd.update:
        if install["sort-version"] > current["sort-version"]:
            return install
        LOGGER.info("%s is already up to date.", current["display-name"])
        return None

    if (not _same_install(install, current)
        and not install_matches_any(current, [tag])):
        if cmd.ask_yn("!Y!Your existing %s install will be replaced by %s. Continue?!W!",
                      current["display-name"], install["display-name"]):
            return install
        LOGGER.debug("Not overwriting existing install.")
        return None

    LOGGER.info("%s is already installed.", current["display-name"])
    return None


def _find_one(cmd, source, tag, *, installed=None, by_id=False, allow_pre=True):
    if by_id:
        LOGGER.debug("Searching for Python with ID %s", tag)
    elif tag:
        LOGGER.verbose("Searching for Python matching %s", tag)
    else:
        LOGGER.verbose("Searching for default Python version")

    download_cache = cmd.scratch.setdefault("install_command.download_cache", {})
    downloader = IndexDownloader(cmd, source, Index, {}, download_cache)
    install = select_package(downloader, tag, cmd.default_platform, by_id=by_id, allow_pre=allow_pre)

    # Ensure the requested source URL is in the install
    if install and source:
        if install.get("source") != source:
            LOGGER.verbose("Storing %s as source of package", sanitise_url(source))
        install = {**install, "source": source}

    if by_id:
        return install
    return _select_existing_install(cmd, install, installed, tag)


def _download_one(cmd, source, install, download_dir, *, must_copy=False):
    package = download_dir / f"{install['id']}-{install['sort-version']}.zip"
    # Preserve nupkg extensions so we can directly reference Nuget packages
    if install["url"].casefold().endswith(".nupkg".casefold()):
        package = package.with_suffix(".nupkg")

    download_cache = cmd.scratch.setdefault("install_command.download_cache", {})
    with ProgressPrinter("Downloading", maxwidth=CONSOLE_MAX_WIDTH) as on_progress:
        package = download_package(cmd, install, package, download_cache, on_progress=on_progress)
    validate_package(install, package)
    if must_copy and package.parent != download_dir:
        import shutil
        dst = download_dir / package.name
        shutil.copyfile(package, dst)
        return dst
    return package


def _preserve_site(cmd, root, install):
    if not root.is_dir():
        return None
    if not cmd.preserve_site_on_upgrade:
        LOGGER.verbose("Not preserving site directory because of config")
        return None
    if cmd.force:
        LOGGER.verbose("Not preserving site directory because of --force")
        return None
    if cmd.repair:
        LOGGER.verbose("Not preserving site directory because of --repair")
        return None

    state = []
    i = 0

    from .aliasutils import DEFAULT_SITE_DIRS
    site_dirs = DEFAULT_SITE_DIRS
    for s in install.get("shortcuts", ()):
        if s.get("kind") == "site-dirs":
            site_dirs = s.get("dirs", ())
            break

    target_root = root.with_name(f"_{root.name}")
    target_root.mkdir(parents=True, exist_ok=True)

    for dirname in site_dirs:
        d = root / dirname
        if not d.is_dir():
            continue

        while True:
            target = target_root / str(i)
            i += 1
            try:
                unlink(target)
                break
            except FileNotFoundError:
                break
            except OSError:
                LOGGER.verbose("Failed to remove %s.", target)
        try:
            LOGGER.info("Preserving %s during update.", d.relative_to(root))
        except ValueError:
            # Just in case a directory goes weird, so we don't break
            LOGGER.verbose("Error information:", exc_info=True)
        LOGGER.verbose("Moving %s to %s", d, target)
        try:
            d.rename(target)
        except OSError:
            LOGGER.warn("Failed to preserve %s during update.", d)
            LOGGER.verbose("Error information:", exc_info=True)
        else:
            state.append((d, target))
    # Append None, target_root last to clean up after restore is done
    state.append((None, target_root))
    return state


def _restore_site(cmd, state):
    if not state:
        return
    for dest, src in state:
        if not dest:
            LOGGER.verbose("Removing preserved directory at %s", src)
            try:
                rmtree(
                    src,
                    "Removing temporary files is taking some time. " +
                    "You can continue to wait or press Ctrl+C to abort. " +
                    "Python has been installed, but some harmless temporary " +
                    "files may remain on disk."
                )
            except KeyboardInterrupt:
                break
            continue
        LOGGER.verbose("Restoring %s from %s after update.", dest, src)
        try:
            for i in src.iterdir():
                if not i.is_dir() and not i.is_file():
                    LOGGER.verbose("Not restoring %s because it is not a " +
                                   "normal file or directory.", i)
                    continue
                d = dest / i.name
                if d.exists():
                    LOGGER.verbose("Not restoring %s because %s exists", i, d)
                    continue
                LOGGER.verbose("Restoring %s to %s", i, d)
                d.parent.mkdir(parents=True, exist_ok=True)
                i.rename(d)
            LOGGER.info("Restored %s", dest.name)
        except OSError:
            LOGGER.warn("Failed to restore %s during update.", dest)
            LOGGER.verbose("TRACEBACK", exc_info=True)


def _install_one(cmd, source, install, *, target=None, package=None):
    if cmd.repair:
        LOGGER.info("Repairing %s.", install['display-name'])
    elif cmd.update:
        LOGGER.info("Updating to %s.", install['display-name'])
    else:
        LOGGER.info("Installing %s.", install['display-name'])
    LOGGER.verbose("Tag: %s\\%s", install['company'], install['tag'])

    if cmd.dry_run:
        LOGGER.info("Skipping rest of install due to --dry-run")
        return

    if package is None:
        package = _download_one(cmd, source, install, cmd.download_dir)

    dest = target or (cmd.install_dir / install["id"])
    metadata_dest = dest / "__install__.json"

    preserved_site = _preserve_site(cmd, dest, install)

    LOGGER.verbose("Extracting %s to %s", package, dest)
    try:
        if not cmd.repair:
            _remove_existing(dest)

        with ProgressPrinter("Extracting", maxwidth=CONSOLE_MAX_WIDTH) as on_progress:
            extract_package(package, dest, on_progress=on_progress, repair=cmd.repair)

        if target:
            unlink(
                metadata_dest,
                "Removing metadata from the install is taking some time. Please " +
                "continue to wait, or press Ctrl+C to abort."
            )
        else:
            _finalize_metadata(cmd, install, metadata_dest)

            LOGGER.debug("Write __install__.json to %s", dest)
            with open(metadata_dest, "w", encoding="utf-8") as f:
                json.dump(install, f, default=str)

    finally:
        # May be letting an exception bubble out here, so we'll handle and log
        # here rather than letting any new ones leave.
        try:
            if dest.is_dir():
                # Install may be broken at this point, but we'll put site back anyway
                _restore_site(cmd, preserved_site)
            else:
                # Install is certainly broken, but we don't want to delete user files
                # Just warn, until we come up with a better idea
                LOGGER.warn("This runtime has been lost due to an error, you will "
                            "need to reinstall.")
        except Exception:
            LOGGER.warn("Unexpected failure finalizing install. See log file for details")
            LOGGER.verbose("TRACEBACK", exc_info=True)

    LOGGER.verbose("Install complete")


def _remove_existing(install_dir):
    try:
        rmtree(
            install_dir,
            "Removing the previous install is taking some time. " +
            "Ensure Python is not running, and continue to wait " +
            "or press Ctrl+C to abort.",
            remove_ext_first=("exe", "dll", "json"),
        )
    except FileExistsError:
        LOGGER.error(
            "Unable to remove previous install. " +
            "Please check your packages directory at %s for issues.",
            install_dir.parent
        )
        raise
    except FilesInUseError:
        LOGGER.error(
            "Unable to remove previous install because files are still in use. " +
            "Please ensure Python is not currently running."
        )
        raise


def _finalize_metadata(cmd, install, merge_from=None):
    """Prepares install metadata for storing locally.

    This includes:
    * filtering out disabled shortcuts
    * preserving original shortcuts
    * sanitising URLs
    """

    if merge_from:
        try:
            with open(merge_from, "r", encoding="utf-8-sig") as f:
                LOGGER.debug("Updating from __install__.json in %s", merge_from.parent)
                for k, v in json.load(f).items():
                    if not install.setdefault(k, v):
                        install[k] = v
        except FileNotFoundError:
            pass
        except (TypeError, ValueError):
            LOGGER.error(
                "Invalid data found in bundled install data. " +
                "Please report this to the provider of your package."
            )
            raise

    if "shortcuts" in install:
        # This saves our original set of shortcuts, so a later repair operation
        # can enable those that were originally disabled.
        shortcuts = install.setdefault("__original-shortcuts", install["shortcuts"])
        if cmd.enable_shortcut_kinds or cmd.disable_shortcut_kinds:
            orig_shortcuts = shortcuts
            shortcuts = []
            for s in orig_shortcuts:
                if cmd.enable_shortcut_kinds and s["kind"] not in cmd.enable_shortcut_kinds:
                    continue
                if cmd.disable_shortcut_kinds and s["kind"] in cmd.disable_shortcut_kinds:
                    continue
                shortcuts.append(s)
        install["shortcuts"] = shortcuts

    install["url"] = sanitise_url(install["url"])
    # If there's a non-empty and non-default source, sanitise it
    if install.get("source") and install["source"] != cmd.fallback_source:
        install["source"] = sanitise_url(install["source"])


def _merge_existing_index(versions, index_json):
    try:
        with open(index_json, "r", encoding="utf-8") as f:
            existing_index = json.load(f)
        list(existing_index["versions"])
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, KeyError, ValueError):
        LOGGER.warn("Existing index file appeared invalid and was overwritten.")
        LOGGER.debug("TRACEBACK", exc_info=True)
    else:
        LOGGER.debug("Merging into existing %s", index_json)
        current = {i["url"].casefold() for i in versions}
        for install in existing_index["versions"]:
            if install.get("url", "").casefold() not in current:
                LOGGER.debug("Merging %s", install.get("url", "<unspecified>"))
                versions.append(install)


def _fatal_install_error(cmd, ex):
    logfile = cmd.get_log_file()
    if logfile:
        LOGGER.error("An error occurred. Please check any output above, "
                     "or the log file, and try again.")
        LOGGER.info("Log file for this session: !Y!%s!W!", logfile)
        LOGGER.info("If you cannot resolve it yourself, please report the error with "
                    "your log file at https://github.com/python/pymanager")
    else:
        LOGGER.error("An error occurred. Please check any output above, "
                     "and try again with -vv for more information.")
        LOGGER.info("If you cannot resolve it yourself, please report the error with "
                    "verbose output file at https://github.com/python/pymanager")
    LOGGER.debug("TRACEBACK:", exc_info=True)
    raise SystemExit(getattr(ex, "winerror", getattr(ex, "errno", 0)) or 1) from ex


def execute(cmd):
    LOGGER.debug("BEGIN install_command.execute: %r", cmd.args)

    cmd.tags = []

    if cmd.virtual_env:
        LOGGER.debug("Clearing virtual_env setting to avoid conflicts during install.")
        cmd.virtual_env = None

    if cmd.refresh:
        if cmd.args:
            LOGGER.warn("Ignoring arguments; --refresh always refreshes all installs.")
        if cmd.dry_run:
            LOGGER.info("Skipping shortcut refresh due to --dry-run")
        else:
            LOGGER.info("Refreshing install registrations.")
            update_all_shortcuts(cmd)
            print_cli_shortcuts(cmd)
            LOGGER.debug("END install_command.execute")
        return

    if cmd.force:
        # Ensure we always do clean installs when --force specified
        cmd.repair = False
        cmd.update = False

    if getattr(cmd, "file", None):
        return _execute_file_install(cmd)

    if cmd.automatic:
        if not cmd.automatic_install:
            LOGGER.debug("automatic_install is not set - exiting")
            raise AutomaticInstallDisabledError()
        LOGGER.info("!B!" + "*" * CONSOLE_MAX_WIDTH + "!W!")

    download_index = {"versions": []}

    if not cmd.by_id:
        for arg in cmd.args:
            if arg.casefold() == "default".casefold():
                LOGGER.debug("Replacing 'default' with '%s'", cmd.default_install_tag)
                cmd.tags.append(tag_or_range(cmd.default_install_tag))
            else:
                try:
                    cmd.tags.append(tag_or_range(arg))
                except ValueError as ex:
                    LOGGER.warn("%s", ex)

        if not cmd.tags and cmd.automatic:
            cmd.tags = [tag_or_range(cmd.default_install_tag)]
    else:
        if cmd.from_script:
            raise ArgumentError("Cannot use --by-id and --from-script together")
        cmd.tags = [arg.casefold() for arg in cmd.args]
        if not cmd.tags:
            raise ArgumentError("One or more IDs are required with --by-id")


    try:
        if cmd.target:
            if len(cmd.tags) > 1:
                raise ArgumentError("Unable to install multiple versions with --target")
            try:
                tag = cmd.tags[0]
            except IndexError:
                if cmd.default_install_tag:
                    LOGGER.debug("No tags provided, installing default tag %s", cmd.default_install_tag)
                    tag = cmd.default_install_tag
                else:
                    LOGGER.debug("No tags provided, installing first runtime in feed")
                    tag = None

            try:
                first_exc = None
                for source in [cmd.source, cmd.fallback_source]:
                    if not source:
                        continue
                    try:
                        install = _find_one(cmd, source, tag, by_id=cmd.by_id)
                        break
                    except LookupError:
                        LOGGER.error("Failed to find a suitable install for '%s'.", tag)
                        raise NoInstallFoundError(tag)
                    except Exception as ex:
                        LOGGER.debug("Capturing error in case fallbacks fail", exc_info=True)
                        first_exc = first_exc or ex
                else:
                    if first_exc:
                        raise first_exc
                    # Reachable if all sources are blank
                    raise RuntimeError("All install sources failed, nothing can be installed.")
                if install:
                    _install_one(cmd, source, install, target=Path(cmd.target))
                return
            except Exception as ex:
                return _fatal_install_error(cmd, ex)

        if cmd.from_script:
            # Have already checked that we are not using --by-id
            from .scriptutils import find_install_from_script
            try:
                spec = find_install_from_script(cmd, cmd.from_script)["tag"]
            except NoInstallFoundError as ex:
                # Usually expect this exception, since we should be installing
                # a runtime that wasn't found.
                spec = ex.tag
            except LookupError:
                spec = None
            if spec:
                cmd.tags.append(tag_or_range(spec))
            else:
                cmd.tags.append(tag_or_range(cmd.default_install_tag))

        installed = list(cmd.get_installs())

        if cmd.download:
            if cmd.force:
                rmtree(cmd.download)
            cmd.download.mkdir(exist_ok=True, parents=True)
            # Do not check for existing installs
            installed = []

        try:
            if not cmd.tags:
                if cmd.repair:
                    LOGGER.verbose("No tags provided, repairing all installs:")
                    for install in installed:
                        # Only try to redownload from the same source
                        _install_one(cmd, install.get('source'), install)
                    # Fallthrough is safe - cmd.tags is empty
                elif cmd.update:
                    LOGGER.verbose("No tags provided, updating all installs:")
                    from .verutils import Version
                    for install in installed:
                        first_exc = None
                        update = None
                        allow_pre = Version(install['sort-version']).is_prerelease
                        for source in [install.get('source'), cmd.source, cmd.fallback_source]:
                            if not source:
                                continue
                            try:
                                update = _find_one(cmd, source, install['id'], by_id=True, allow_pre=allow_pre)
                                if update:
                                    break
                            except LookupError:
                                LOGGER.error("Failed to find a suitable update for '%s'.", install['id'])
                                raise NoInstallFoundError(install.get('tag'))
                            except Exception as ex:
                                LOGGER.debug("Capturing error in case fallbacks fail", exc_info=True)
                                first_exc = first_exc or ex
                        else:
                            if first_exc:
                                raise first_exc
                            # Reachable if all sources are blank
                            raise RuntimeError("All install sources failed, nothing can be updated.")
                        if update and update["sort-version"] > install["sort-version"]:
                            _install_one(cmd, source, update)
                        else:
                            LOGGER.verbose(
                                "No new version available for %s\\%s '%s'.",
                                install["company"], install["tag"],
                                install["display-name"],
                            )
                    # Fallthrough is safe - cmd.tags is empty
                else:
                    raise ArgumentError("Specify at least one tag to install, or 'default' for "
                                        "the latest recommended release.")

            installs = []
            first_exc = None
            for source in [cmd.source, cmd.fallback_source]:
                if not source:
                    continue
                LOGGER.debug("Searching %s", source)
                try:
                    for tag in cmd.tags:
                        install = _find_one(cmd, source, tag, installed=installed, by_id=cmd.by_id)
                        if install:
                            installs.append(install)
                    break
                except LookupError:
                    LOGGER.error("Failed to find a suitable install for '%s'.", tag)
                    raise NoInstallFoundError(tag)
                except (AssertionError, AttributeError, TypeError):
                    # These errors should never happen.
                    raise
                except Exception as ex:
                    LOGGER.debug("Capturing error in case fallbacks fail", exc_info=True)
                    first_exc = first_exc or ex
            else:
                if first_exc:
                    raise first_exc
                # Reachable if all sources are blank
                raise RuntimeError("All install sources failed, nothing can be installed.")
            for install in installs:
                if cmd.download:
                    LOGGER.info("Downloading %s", install["display-name"])
                    package = _download_one(cmd, source, install, cmd.download, must_copy=True)
                    install_idx = {
                        **install,
                        "url": package.name,
                    }
                    install_idx.pop("source", None)
                    download_index["versions"].append(install_idx)
                else:
                    _install_one(cmd, source, install)
        except ArgumentError:
            raise
        except NoInstallFoundError as ex:
            raise SystemExit(1) from ex
        except Exception as ex:
            return _fatal_install_error(cmd, ex)

        if cmd.download:
            _merge_existing_index(download_index["versions"], cmd.download / "index.json")
            with open(cmd.download / "index.json", "w", encoding="utf-8") as f:
                json.dump(download_index, f, indent=2, default=str)
            LOGGER.info("Offline index has been generated at !Y!%s!W!.", cmd.download)
            LOGGER.info(
                "Use '!G!py install -s .\\%s [tags ...]!W!' to install from this index.",
                cmd.download.name
            )
        else:
            if cmd.dry_run:
                LOGGER.info("Skipping shortcut refresh due to --dry-run")
            else:
                update_all_shortcuts(cmd)
                if not cmd.automatic:
                    print_cli_shortcuts(cmd)

    finally:
        if cmd.automatic:
            LOGGER.info("To see all available commands, run '!G!py help!W!'")
            LOGGER.info("!B!" + "*" * CONSOLE_MAX_WIDTH + "!W!")

        LOGGER.debug("END install_command.execute")


def _check_direct_file_target(cmd):
    import os
    from .urlutils import file_url_to_path

    target = Path(os.path.realpath(cmd.target))
    for label, source in (("package", cmd.file), ("catalog", cmd.cat_file)):
        if not source or not str(source).casefold().startswith("file:"):
            continue
        source = Path(os.path.realpath(file_url_to_path(source)))
        if source == target:
            overlaps = True
        else:
            try:
                source.relative_to(target)
            except ValueError:
                overlaps = False
            else:
                overlaps = True
        if overlaps:
            raise ArgumentError(
                f"--target would delete the local {label} file. Choose a different target."
            )


def _execute_file_install(cmd):
    if cmd.automatic:
        if not cmd.automatic_install:
            raise AutomaticInstallDisabledError()
        raise ArgumentError("--file cannot be used for automatic installs")

    if cmd.target:
        _check_direct_file_target(cmd)

    import tempfile
    import zipfile

    temp_dir = Path(tempfile.mkdtemp(prefix="pymanager-"))
    package = temp_dir / "package.zip"
    cat_file = temp_dir / "package.cat" if cmd.cat_file else None
    try:
        try:
            with ProgressPrinter("Downloading", maxwidth=CONSOLE_MAX_WIDTH) as on_progress:
                _download_direct_file(cmd, cmd.file, package, on_progress=on_progress)

            if cmd.cat_file:
                from _native import verify_trust
                with ProgressPrinter("Downloading catalog", maxwidth=CONSOLE_MAX_WIDTH) as on_progress:
                    _download_direct_file(cmd, cmd.cat_file, cat_file, on_progress=on_progress)
                settings = getattr(cmd, "source_settings", {}).get(sanitise_url(cmd.file), {})
                try:
                    verify_trust(
                        package,
                        cat_file,
                        settings.get("required_root_subject"),
                        settings.get("required_publisher_subject"),
                        settings.get("required_publisher_eku"),
                    )
                except OSError as ex:
                    LOGGER.error("The package catalog could not be verified: %s", ex)
                    raise
                LOGGER.info("The package catalog signature was successfully verified.")
                # If the package metadata also carries a digest, keep the
                # existing package hash check as an additional constraint.
                install = _read_install_from_package(package, cmd.file)
                if "hash" in install:
                    validate_package(install, package)
            else:
                LOGGER.warn("No catalog was provided. Package signature and integrity were not verified.")
                install = _read_install_from_package(package, cmd.file)

            cmd.tags = [tag_or_range(install["tag"])]
            if cmd.target:
                selected = install
            elif cmd.repair:
                # The supplied archive is the requested repair source. Keep its
                # embedded metadata; _install_one retains the existing repair
                # extraction and merge behavior.
                selected = install
            else:
                installed = list(cmd.get_installs())
                selected = _select_existing_install(cmd, install, installed, cmd.tags[0])
            if not selected:
                return

            _install_one(cmd, None, selected, target=Path(cmd.target) if cmd.target else None, package=package)
            if not cmd.target and not cmd.dry_run:
                update_all_shortcuts(cmd)
                print_cli_shortcuts(cmd)
        except (ArgumentError, AutomaticInstallDisabledError):
            raise
        except Exception as ex:
            if isinstance(ex, (InvalidInstallError, HashMismatchError, zipfile.BadZipFile, ValueError)):
                LOGGER.error("Unable to install package from %s: %s", sanitise_url(cmd.file), ex)
            elif isinstance(ex, (OSError, RuntimeError)):
                LOGGER.error("Unable to install package from %s: %s", sanitise_url(cmd.file), ex)
            return _fatal_install_error(cmd, ex)
    finally:
        rmtree(temp_dir)



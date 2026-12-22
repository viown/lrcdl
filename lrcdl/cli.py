import os
import sys
import errno
import locale
import logging
from collections import Counter
import click
from mutagen import MutagenError
from lrcdl.track import Track, SUPPORTED_EXTENSIONS
from lrcdl.options import Options
from lrcdl.provider import VERSION
from lrcdl.log import logger, add_log_file, remove_log_file
from lrcdl.exceptions import (
    UnsupportedExtension,
    LyricsAlreadyExists,
    LyricsNotAvailable,
    TrackNotFound,
    NotEnoughMetadata,
    RequestFailed,
    RateLimited,
    InvalidAudioFile
)

def echo(message):
    # File names can contain characters the terminal's encoding can't represent
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    click.echo(message.encode(encoding, "backslashreplace").decode(encoding))

def report(message, level=logging.INFO):
    """Print a message and record it in the log file, if there is one"""
    echo(message)
    logger.log(level, click.unstyle(message))

def error(message):
    echo(f"{click.style('Error:', fg='red')} {message}")
    logger.error(click.unstyle(message))

def read_cache(path):
    with open(path, 'rb') as cachefile:
        data = cachefile.read()

    try:
        content = os.fsdecode(data)
    except UnicodeDecodeError:
        # Older versions on Windows wrote the cache in the system's default encoding
        content = data.decode(locale.getpreferredencoding(False), errors="replace")

    # Older versions stored paths as given on the command line, which may be relative
    lines = content.replace('\r\n', '\n').split('\n')
    return {os.path.abspath(line) for line in lines if line}

def write_cache(path, skip):
    # File names aren't always valid UTF-8, so store their original bytes
    data = b'\n'.join(sorted(os.fsencode(entry) for entry in skip))
    path = os.path.realpath(path)
    temp_path = path + ".tmp"

    # Replace the cache only once the new one is complete, so a failed save can't wipe it
    try:
        with open(temp_path, 'wb') as cachefile:
            cachefile.write(data)
        os.replace(temp_path, path)
    except OSError as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        if e.errno not in (errno.EACCES, errno.EPERM, errno.EBUSY):
            raise
        # The folder may be read-only or the cache a mount point, so write to it directly
        with open(path, 'wb') as cachefile:
            cachefile.write(data)

@click.command()
@click.option('--download-path', '-p', help="Optionally specify a custom download path to place the LRC file")
@click.option('--cache', '-c', help='An optional cache file to skip already-checked files on next run (used with --recursive only)')
@click.option('--recursive', '-r', is_flag=True, help='Recursively search for tracks and download lyrics for them')
@click.option('--include-plain', is_flag=True, help='Download plain, non-timed lyrics when timed lyrics are not available')
@click.option('--title', help='Override file metadata and specify a manual title')
@click.option('--album', help='Override file metadata and specify a manual album')
@click.option('--artist', help='Override file metadata and specify a manual artist')
@click.option('--log-file', '-l', help='Append a timestamped log of each run to this file')
@click.argument('path', type=click.Path())
def lrcdl(path, log_file, **kwargs):
    if not log_file:
        run(path, **kwargs)
        return

    try:
        handler = add_log_file(log_file)
    except OSError as e:
        error(f"Could not open log file: {e}")
        return

    try:
        logger.info(f"Started lrcdl {VERSION} for {path}")
        run(path, **kwargs)
    except KeyboardInterrupt:
        logger.warning("Interrupted")
        raise
    except Exception:
        logger.exception("Stopped by an unexpected error")
        raise
    finally:
        remove_log_file(handler)

def run(path, title, album, artist, cache, recursive, include_plain, download_path):
    options = Options(
        cache=cache,
        recursive=recursive,
        title=title,
        album=album,
        artist=artist,
        include_plain=include_plain,
        download_path=download_path
    )

    tracks = []
    skip = set()
    results = Counter()

    if cache and not recursive:
        error("--cache can only be used with --recursive")
        return

    if recursive:
        if cache and os.path.isdir(cache):
            error("Invalid cache, must be a file")
            return
        elif cache and os.path.exists(cache):
            skip = read_cache(cache)

        if not os.path.isdir(path):
            error("You must specify a directory when --recursive is on")
            return
        if title or album or artist:
            error("You cannot specify --title, --album or --artist when --recursive is on")
            return
        if download_path:
            error("You cannot specify --download-path when --recursive is on")
            return
        
        def unreadable_folder(e):
            error(f"Could not read folder {e.filename}: {e.strerror}")

        echo("Scanning directory...")
        for subdir, _, files in os.walk(path, onerror=unreadable_folder):
            for file in files:
                full_path = os.path.join(subdir, file)
                name, ext = os.path.splitext(full_path)
                if ext.lower() in SUPPORTED_EXTENSIONS and not os.path.exists(name + ".lrc") and os.path.abspath(full_path) not in skip:
                    tracks.append(full_path)
        report(f"Found {len(tracks)} tracks to check")
    else:
        tracks.append(path)

    try:
        for i, track_path in enumerate(tracks):
            progress = f"({i+1}/{len(tracks)})"
            echo(f"Downloading lyrics for {click.style(track_path, bold=True)} {progress}")
        
            try:
                track = Track(track_path)
                track.download_lyrics(options)
                results["downloaded"] += 1
                report(f"Lyrics successfully downloaded for {click.style(track_path, bold=True)}")
            except IsADirectoryError:
                results["failed"] += 1
                error(f"A directory was specified when a file path was expected: {track_path}")
            except FileNotFoundError:
                results["failed"] += 1
                error(f"Specified path could not be found: {track_path}")
            except UnsupportedExtension:
                results["failed"] += 1
                error(f"Invalid format for {track_path}, supported extensions are: {', '.join(SUPPORTED_EXTENSIONS)}")
            except LyricsAlreadyExists:
                report(f"Lyrics already exist for {click.style(track_path, bold=True)}. Skipping")
            except NotEnoughMetadata as e:
                results["missing metadata"] += 1
                report(f"Not enough metadata for {click.style(track_path, bold=True)}. Missing: ({', '.join(e.args[0])}). Specify them manually using --title, --album, and --artist", logging.WARNING)
            except (LyricsNotAvailable, TrackNotFound):
                skip.add(os.path.abspath(track_path))
                results["not found"] += 1
                report(f"Could not find suitable lyrics for {click.style(track_path, bold=True)}")
            except RateLimited as e:
                results["failed"] += 1
                error(f"{e}. Stopped at {track_path}, try again later")
                break
            except RequestFailed as e:
                results["failed"] += 1
                # Error responses can be whole HTML pages, so keep them to one short line
                reason = " ".join(e.args[0].split())[:200]
                report(f"Request failed while fetching lyrics for {click.style(track_path, bold=True)}: {reason}", logging.ERROR)
            except (MutagenError, InvalidAudioFile):
                results["failed"] += 1
                error(f"Failed to open file {track_path}, possibly invalid data.")
            except OSError as e:
                results["failed"] += 1
                error(f"Could not save lyrics for {track_path}: {e.strerror or e}")
    finally:
        if recursive:
            summary = ", ".join(f"{results[name]} {name}" for name in ("downloaded", "not found", "missing metadata", "failed"))
            report(f"Results: {summary}")
        # Save progress even if the run is interrupted or fails partway through
        if cache:
            write_cache(cache, skip)

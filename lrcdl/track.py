import os
import mutagen
from lrcdl import provider
from lrcdl.utils import get_metadata
from lrcdl.exceptions import (
    LyricsAlreadyExists,
    UnsupportedExtension,
    LyricsNotAvailable,
    NotEnoughMetadata,
    InvalidAudioFile
)

SUPPORTED_EXTENSIONS = [".mp3", ".flac", ".m4a"]

class Track:
    def __init__(self, path):
        self.path = path
        self.split_path = os.path.splitext(self.path)

        if not os.path.exists(self.path):
            raise FileNotFoundError()
        if not os.path.isfile(self.path):
            raise IsADirectoryError()
        if self.split_path[1].lower() not in SUPPORTED_EXTENSIONS:
            raise UnsupportedExtension()
        
        self.file = mutagen.File(self.path)

        # mutagen returns None when it doesn't recognize the file's format
        if self.file is None:
            raise InvalidAudioFile()

    def download_lyrics(self, options):
        metadata = get_metadata(self.file)
        title = options.title or metadata.get("title")
        album = options.album or metadata.get("album")
        artist = options.artist or metadata.get("artist")
        download_path = options.download_path or self.split_path[0] + ".lrc"

        if os.path.exists(download_path):
            raise LyricsAlreadyExists()
        if not (title and album and artist):
            missing = []

            if not title:
                missing.append("title")
            if not album:
                missing.append("album")
            if not artist:
                missing.append("artist")

            raise NotEnoughMetadata(missing)

        lyrics = provider.get_lyrics(title, artist, album, round(self.file.info.length))

        lyrics_text = None

        if lyrics["syncedLyrics"]:
            lyrics_text = lyrics["syncedLyrics"]
        elif lyrics["plainLyrics"] and options.include_plain:
            lyrics_text = lyrics["plainLyrics"]
        else:
            raise LyricsNotAvailable()
        
        try:
            with open(download_path, "w", encoding="utf-8") as f:
                f.write(lyrics_text)
        except BaseException:
            # Don't leave a partial file behind, as later runs would treat it as done
            if os.path.exists(download_path):
                os.remove(download_path)
            raise

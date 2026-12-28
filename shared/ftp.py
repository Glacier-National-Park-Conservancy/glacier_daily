"""
This module provides FTP functionalities including deleting old files and uploading new files.
"""

import contextlib
import ftplib
import socket
from datetime import UTC, datetime, timedelta
from ftplib import FTP
from time import sleep

from shared.datetime_utils import now_mountain
from shared.logging_config import get_logger
from shared.settings import get_settings

logger = get_logger(__name__)

_FTP_RETENTION_DAYS = 180
_FTP_TIMEOUT_SECS = 60
_UPLOAD_ATTEMPTS = 3
_RETRY_DELAY_SECS = 5

# Failures where a fresh connection may help. Permission errors and missing
# local files are left out: they would fail the same way again.
_RETRYABLE_ERRORS = (
    ConnectionError,
    TimeoutError,
    socket.gaierror,
    EOFError,
    ftplib.error_temp,
)


def delete_on_first(ftp: FTP) -> None:
    """
    Deletes files on the FTP server that are older than 6 months if the current date is the first of the month.

    Args:
        ftp (FTP): An instance of the FTP class connected to the server.
    """
    current_date = now_mountain()

    if current_date.day == 1:
        logger.info("First of the month: deleting files over 6 months old.")
        six_months_ago = current_date - timedelta(days=_FTP_RETENTION_DAYS)
        files = ftp.nlst()

        # Iterate through the files and delete those older than 6 months
        for file in files:
            try:
                ftp.size(file)
            except ftplib.error_perm:
                continue

            file_modification_date = ftp.sendcmd("MDTM " + file)
            file_modification_date = datetime.strptime(
                file_modification_date[4:], "%Y%m%d%H%M%S"
            ).replace(tzinfo=UTC)

            if file_modification_date < six_months_ago:
                ftp.delete(file)


class FTPSession:
    """Reusable FTP session that holds one connection open
    for multiple uploads."""

    def __init__(self) -> None:
        self._ftp: FTP | None = None
        self._connection_lost = False
        self._cleaned_dirs: set[str] = set()

    def __enter__(self) -> "FTPSession":
        self._connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._ftp:
            with contextlib.suppress(OSError, *ftplib.all_errors):
                self._ftp.quit()
            self._ftp = None

    def _connect(self) -> FTP:
        """Open and log in a new connection, replacing any existing one."""
        settings = get_settings()
        self._ftp = FTP(settings.FTP_SERVER, timeout=_FTP_TIMEOUT_SECS)  # noqa: S321
        self._ftp.login(settings.FTP_USERNAME, settings.FTP_PASSWORD)
        self._connection_lost = False
        return self._ftp

    def _reconnect(self) -> FTP:
        """Drop a connection that may be dead and open a new one."""
        if self._ftp:
            # close(), not quit(): the server may no longer be answering.
            with contextlib.suppress(OSError):
                self._ftp.close()
        return self._connect()

    def _upload_once(
        self, ftp: FTP, directory: str, filename: str, file: str | None
    ) -> list[str]:
        """Upload one file and return the directory listing."""
        ftp.cwd("/")
        ftp.cwd(directory)

        if directory not in self._cleaned_dirs:
            delete_on_first(ftp)
            self._cleaned_dirs.add(directory)
        if file:
            temp_filename = f"{filename}.tmp"
            with open(file, "rb") as f:
                ftp.storbinary("STOR " + temp_filename, f)
            ftp.rename(temp_filename, filename)

        return ftp.nlst()

    def upload(
        self, directory: str, filename: str, file: str | None = None
    ) -> tuple[str, list[str]]:
        """Upload a file reusing the existing connection. Runs delete_on_first once per directory.

        If the connection drops, reconnects and uploads the file again. Returns
        an empty URL if the upload still fails.
        """
        if self._ftp is None:
            raise RuntimeError("FTPSession must be used as a context manager")

        for attempt in range(1, _UPLOAD_ATTEMPTS + 1):
            try:
                ftp = self._reconnect() if self._connection_lost else self._ftp
                files = self._upload_once(ftp, directory, filename, file)
            except Exception as e:
                if isinstance(e, _RETRYABLE_ERRORS):
                    self._connection_lost = True
                if self._connection_lost and attempt < _UPLOAD_ATTEMPTS:
                    logger.warning(
                        "Upload of %s failed (attempt %d of %d), reconnecting: %s",
                        filename,
                        attempt,
                        _UPLOAD_ATTEMPTS,
                        e,
                    )
                    sleep(_RETRY_DELAY_SECS)
                    continue
                logger.error("Failed upload %s: %s", filename, e)
                break
            url = f"https://glacier.org/daily/{directory}/{filename}" if file else ""
            return url, files

        return "", []

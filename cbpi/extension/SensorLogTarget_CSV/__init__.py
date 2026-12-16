# -*- coding: utf-8 -*-
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import functools
import logging
import os
try:
    import pwd
    module_pwd = True
except:
    module_pwd = False
import shutil
import random
import threading
import time
from logging.handlers import RotatingFileHandler
from unittest.mock import MagicMock, patch

import urllib3
from cbpi.api import *
from cbpi.api.config import ConfigType

logger = logging.getLogger(__name__)


class BatchingRotatingFileHandler(RotatingFileHandler):
    """A rotating log that writes in batches instead of once per reading.

    Sensor readings arrive about once a second per sensor. The stock handler
    writes and flushes each one, so three sensors produce roughly ten thousand
    tiny writes an hour - around fifty thousand over a brew day, each about
    twenty-five bytes.

    On an SD card the cost of a write is not the bytes, it is the erase block.
    A twenty-five byte append can force a page program and, eventually, an
    erase of a block tens or hundreds of times larger. That write amplification
    is what wears out cards in controllers that otherwise sit idle, and losing
    the card mid-brew loses the rig.

    Batching a minute of readings into one write removes about 98% of those
    operations without losing a single sample from the chart. The cost is
    bounded and stated: up to `flush_seconds` of readings may be lost if power
    is cut, which is acceptable for a chart and is why nothing that matters for
    safety or recovery is written through here.

    The batch is also written in one call, which matters more than SD wear once
    the logs live on a network share: see the executor note in log_data_to_CSV.
    """

    def __init__(self, *args, flush_seconds=60, max_records=600, **kwargs):
        super().__init__(*args, **kwargs)
        self._buf_lock = threading.Lock()
        self._pending = []
        self._last_flush = time.monotonic()
        self.flush_seconds = max(0.0, float(flush_seconds))
        self.max_records = max(1, int(max_records))
        # The LogController whose clock moves this log follows, and how many of them its file has a row for
        # (clock_moved).
        self.clock_log = None
        self.clock_moves_seen = 0

    def _restamp_line(self, line, clock_when, moves):
        # A reading taken before CraftBeerPi's clock moved, reaching here after the file says it moved: on the
        # moved clock, as the rows around it are.
        if self.clock_log is not None and moves is not None and moves < self.clock_moves_seen:
            line = self.clock_log.restamped(line, clock_when, moves, self.clock_moves_seen)
        return line

    def stage(self, line, clock_when=None, clock_moves=None):
        """Buffer one formatted CSV row in memory without disk I/O; return True when a flush is due."""
        if getattr(self, "_closed", False):
            return False
        with self._buf_lock:
            line = self._restamp_line(line, clock_when, clock_moves)
            self._pending.append(line)
            due = time.monotonic() - self._last_flush >= self.flush_seconds
            return self.flush_seconds <= 0 or due or len(self._pending) >= self.max_records

    def emit(self, record):
        # Closed - the log cleared or archived - it writes nothing. A reading
        # already on its way here when it closed would otherwise open the file
        # again, and put its row back where the log was just taken away.
        if getattr(self, "_closed", False):
            return
        try:
            line = self.format(record)
            moves = getattr(record, "clock_moves", None)
            with self._buf_lock:
                line = self._restamp_line(line, getattr(record, "clock_when", None), moves)
                self._pending.append(line)
                due = time.monotonic() - self._last_flush >= self.flush_seconds
                need_flush = False
                if self.flush_seconds <= 0 or due or len(self._pending) >= self.max_records:
                    need_flush = True
        except Exception:  # noqa: BLE001 - never let logging break a brew day
            self.handleError(record)
            return
        if need_flush:
            self.flush()

    def clock_moved(self, row, moves):
        """CraftBeerPi's clock moved (LogController.clock_moved): what this log holds written, then `row`, which says
        the clock moved, the `moves`-th time. A reading taken before and reaching here after is put on the moved clock
        (emit)."""
        with self._buf_lock:
            self._pending.append(row)
            self.clock_moves_seen = max(self.clock_moves_seen, int(moves))
        self.flush()

    def flush(self):
        """Write everything buffered as a single append."""
        self.acquire()
        try:
            with self._buf_lock:
                if not self._pending:
                    batch = None
                else:
                    batch, self._pending = self._pending, []
                    self._last_flush = time.monotonic()
            if not batch:
                super().flush()
                return
            payload = "".join(line + self.terminator for line in batch)
            try:
                if self.stream is None:
                    self.stream = self._open()
                # Roll over on the whole batch rather than per line, so one
                # flush is never split across two files. This is what
                # shouldRollover does, done directly because that method sizes
                # a LogRecord and there is no record here, only text.
                if self.maxBytes > 0:
                    self.stream.seek(0, 2)
                    if self.stream.tell() + len(payload) >= self.maxBytes:
                        self.doRollover()
                        if self.stream is None:
                            self.stream = self._open()
                self.stream.write(payload)
                super().flush()
            except Exception:  # noqa: BLE001
                # A failed write must not take the controller with it, and must
                # not spin: the batch is already dropped.
                logger.warning("Could not write sensor log batch", exc_info=True)
        finally:
            self.release()

    def close(self):
        try:
            self.flush()
        finally:
            super().close()


class SensorLogTargetCSV(CBPiExtension):

    def __init__(self, cbpi):  # called from cbpi on start
        self.cbpi = cbpi
        self._executor = None
        self.logfiles = self.cbpi.config.get("CSVLOGFILES", "Yes")
        if self.logfiles == "No":
            return  # never run()
        app = getattr(cbpi, "app", None)
        if app is not None and hasattr(app, "on_cleanup"):
            app.on_cleanup.append(self._shutdown_executor)
        self._task = asyncio.create_task(self.run())  # one time run() only

    def _io_executor(self):
        """Dedicated single-thread executor so disk flushes never starve the shared default pool."""
        ex = getattr(self, "_executor", None)
        if ex is None:
            ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cbpi-csv-log")
            self._executor = ex
        return ex

    async def _shutdown_executor(self, _app=None):
        ex = getattr(self, "_executor", None)
        if ex is not None:
            self._executor = None
            ex.shutdown(wait=False)

    async def run(self):  # called by __init__ once on start if CSV is enabled
        self.listener_ID = self.cbpi.log.add_sensor_data_listener(self.log_data_to_CSV)
        logger.info("CSV sensor log target listener ID: {}".format(self.listener_ID))

    async def log_data_to_CSV(
        self, cbpi, id: str, value: str, formatted_time, name
    ):  # called by log_data() hook from the log file controller
        self.logfiles = self.cbpi.config.get("CSVLOGFILES", "Yes")
        if self.logfiles == "No":
            # We intentionally do not unsubscribe the listener here because then we had no way of resubscribing him without a restart of cbpi
            # as long as cbpi was STARTED with CSVLOGFILES set to Yes this function is still subscribed, so changes can be made on the fly.
            # but after initially enabling this logging target a restart is required.
            return
        if id not in self.cbpi.log.datalogger:
            # Sized to hold a brew day, not an hour.
            #
            # 100 KB x 3, 400 KB per sensor, would hold about three and a half
            # hours: a real sensor logs about once a second at roughly 32 bytes
            # a row, so the chart would silently lose the start of a mash before
            # the boil is over, and the one time anyone reads back a whole
            # session is after something went wrong.
            #
            # 500 KB x 5 is 3 MB per sensor, about 26 hours at one row a
            # second. Three sensors is 9 MB, which is nothing on the smallest
            # card anyone runs this on, and rotation still bounds it.
            max_bytes = int(self.cbpi.config.get("SENSOR_LOG_MAX_BYTES", 500000))
            backup_count = int(self.cbpi.config.get("SENSOR_LOG_BACKUP_COUNT", 5))
            # How long a reading may sit in memory before it reaches the disk.
            # Configurable rather than fixed because the right answer depends
            # on the storage: 60 s suits an SD card, 0 restores the original
            # write-every-reading behaviour for anyone who wants it.
            flush_seconds = float(self.cbpi.config.get("SENSOR_LOG_FLUSH_SECONDS", 60))

            data_logger = logging.getLogger("cbpi.sensor.%s" % id)
            data_logger.propagate = False
            data_logger.setLevel(logging.DEBUG)
            try:
                handler = BatchingRotatingFileHandler(
                    os.path.join(self.cbpi.log.logsFolderPath, f"sensor_{id}.log"),
                    maxBytes=max_bytes,
                    backupCount=backup_count,
                    flush_seconds=flush_seconds,
                )
            except Exception as e:
                logger.error("Error creating log file handler: %s", e)
                try:
                    logger.warning(
                        "Trying to set rights for cbpi user on the log folder and file"
                        )
                    user = pwd.getpwuid(os.getuid()).pw_name
                    file= os.path.join(self.cbpi.log.logsFolderPath, f"sensor_{id}.log")
                    shutil.os.system(f'sudo chown {user}:{user} {file}')

                    handler = BatchingRotatingFileHandler(
                        os.path.join(self.cbpi.log.logsFolderPath, f"sensor_{id}.log"),
                        maxBytes=max_bytes,
                        backupCount=backup_count,
                        flush_seconds=flush_seconds,
                    )
                except Exception as e:
                    logger.error("Error creating log file handler after trying to set rights: %s", e)
                    return

            # Exactly one handler per sensor logger.
            #
            # logging.getLogger() returns a process-global singleton, and this
            # block is re-entered whenever the datalogger dict has lost the id -
            # after clear_log, or a sensor edit. Attaching ANOTHER
            # RotatingFileHandler on each pass would leave the file with
            # several open handles. On Windows the rollover then fails outright
            # (os.rename cannot move a file another handle holds) and sensor
            # logging stops; on Linux it survives but writes every reading two
            # or three times. Either way the chart is wrong.
            for existing in list(data_logger.handlers):
                try:
                    data_logger.removeHandler(existing)
                    existing.close()
                except Exception as e:
                    logger.warning("Could not close old log handler: %s", e)

            data_logger.addHandler(handler)
            # Rows of readings taken before a move of CraftBeerPi's clock are put on the moved clock as they are
            # written (emit); this new file already follows every move so far.
            handler.clock_log = self.cbpi.log
            handler.clock_moves_seen = len(getattr(self.cbpi.log, "clock_moves", None) or ())
            self.cbpi.log.datalogger[id] = data_logger

        # Buffer in memory on the event loop (microseconds, no disk I/O) and
        # only offload actual disk flushes to a dedicated single-thread executor
        # so sensor logging never floods the shared default threadpool.
        entry = "%s,%s" % (formatted_time, str(value))
        target = self.cbpi.log.datalogger[id]
        # When the reading was taken, and after how many moves of CraftBeerPi's clock (LogController.LogStamp).
        clock_when = getattr(formatted_time, "when", None)
        clock_moves = getattr(formatted_time, "moves", None)
        batch_handler = next(
            (h for h in target.handlers if isinstance(h, BatchingRotatingFileHandler)),
            None,
        )
        if batch_handler is not None:
            if not batch_handler.stage(entry, clock_when=clock_when, clock_moves=clock_moves):
                return
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(self._io_executor(), batch_handler.flush)
            except RuntimeError:
                batch_handler.flush()
            return

        extra = {"clock_when": clock_when, "clock_moves": clock_moves}
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(self._io_executor(), functools.partial(target.info, entry, extra=extra))
        except RuntimeError:
            target.info(entry, extra=extra)


def setup(cbpi):
    cbpi.plugin.register("SensorLogTargetCSV", SensorLogTargetCSV)

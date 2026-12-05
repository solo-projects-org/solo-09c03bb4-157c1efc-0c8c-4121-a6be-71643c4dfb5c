# -*- coding: utf-8 -*-
"""旧版底册内容指纹的后台补算。

修正指纹算法后，历史版本的 ``content_sha256_v2`` 为 NULL，由本模块在
后台逐批重算并写回：

- 每版一个短事务，补算期间上传/核验照常进行（不长时间占写锁）；
- 写入幂等：进程重启、容器重建后从剩余未补算的版本接着做；
- 多 worker 并发执行安全（同一版算出的指纹相同，后写者无操作）；
- 全部补算完成后线程自行退出；已补算的指纹持久化在库中，
  之后查询直接读取保存值，不再重算。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time

from . import db

BATCH_SIZE = 20
IDLE_SLEEP_SECONDS = 0.05
ERROR_RETRY_SECONDS = 1.0
MAX_CONSECUTIVE_ERRORS = 10


def run(db_path: str, logger: logging.Logger | None = None) -> int:
    """循环补算直到没有待补算版本，返回本次补算的版本数。"""
    log = logger or logging.getLogger(__name__)
    total = 0
    errors = 0
    while True:
        try:
            with db.get_db(db_path) as conn:
                done = db.backfill_batch(conn, BATCH_SIZE)
            errors = 0
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return total  # 库未初始化：无事可做
            errors += 1
            if errors >= MAX_CONSECUTIVE_ERRORS:
                log.error("指纹补算连续失败 %d 次，暂停；下次启动时继续", errors)
                return total
            log.warning("指纹补算暂时失败（%s），%.1f 秒后重试",
                        exc, ERROR_RETRY_SECONDS)
            time.sleep(ERROR_RETRY_SECONDS)
            continue
        except sqlite3.Error:
            errors += 1
            if errors >= MAX_CONSECUTIVE_ERRORS:
                log.exception("指纹补算连续失败 %d 次，暂停；下次启动时继续",
                              errors)
                return total
            log.exception("指纹补算出错，%.1f 秒后重试", ERROR_RETRY_SECONDS)
            time.sleep(ERROR_RETRY_SECONDS)
            continue
        if done == 0:
            if total:
                log.info("历史版本指纹补算完成，共 %d 版", total)
            return total
        total += done
        time.sleep(IDLE_SLEEP_SECONDS)


def start_thread(app, db_path: str) -> threading.Thread:
    """以守护线程方式启动补算；应用进程退出不影响已落库的进度。"""
    thread = threading.Thread(
        target=run, args=(db_path, app.logger),
        name="hash-backfill", daemon=True,
    )
    thread.start()
    return thread

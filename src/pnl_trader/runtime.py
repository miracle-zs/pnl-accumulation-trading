"""Application configuration and Binance USDⓈ-M Futures composition root."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import signal

import httpx

from .adapters.binance import BinanceFuturesGateway
from .adapters.process_lock import ProcessFileLock
from .adapters.serverchan import ServerChanNotifier
from .adapters.sqlite import SQLiteStateStore
from .application.execution import ExecutionCoordinator
from .application.review_batch import ReconciledReviewBatchSource
from .application.review_executor import SymbolReviewExecutor
from .application.review_run import ReviewRunCoordinator
from .application.scheduler import PeriodicReviewScheduler
from .application.universe import UniverseCatalog


logger = logging.getLogger(__name__)


def require_secret(name: str) -> str:
    """Read a required secret from the environment."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"required secret {name} is missing from the process environment")
    return value


def optional_secret(name: str) -> str | None:
    """Read a secret when configured, without making it a startup requirement."""
    value = os.environ.get(name, "").strip()
    return value or None


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    data_dir: Path
    pause_dca: bool = False

    @classmethod
    def from_environment(cls) -> RuntimeConfig:
        """Load local runtime values."""
        data_dir_value = os.environ.get("PNL_DATA_DIR", "").strip()
        if not data_dir_value:
            raise ValueError("required environment variable PNL_DATA_DIR is missing")
        data_dir = Path(data_dir_value).expanduser().resolve()

        pause_dca_raw = os.environ.get("PNL_PAUSE_DCA", "").strip().lower()
        if pause_dca_raw in {"", "0", "false", "no", "off"}:
            pause_dca = False
        elif pause_dca_raw in {"1", "true", "yes", "on"}:
            pause_dca = True
        else:
            raise ValueError(
                f"invalid boolean value for PNL_PAUSE_DCA: {pause_dca_raw!r}"
            )

        return cls(
            data_dir=data_dir,
            pause_dca=pause_dca,
        )

def validate_runtime_config(config: RuntimeConfig) -> dict[str, object]:
    """Validate local settings without network or database writes."""
    require_secret("BINANCE_API_KEY")
    require_secret("BINANCE_API_SECRET")
    ancestor = config.data_dir
    while not ancestor.exists():
        ancestor = ancestor.parent
    if not ancestor.is_dir():
        raise ValueError(f"data directory path contains a non-directory: {ancestor}")
    return {
        "status": "valid",
        "mode": "Binance USDⓈ-M Futures",
        "data_dir": str(config.data_dir),
        "pause_dca": config.pause_dca,
        "checked": "required local settings only; exchange credentials and permissions are not verified",
    }


async def run_application(config: RuntimeConfig) -> None:
    """Compose adapters and keep the Binance Futures service alive until shutdown."""

    api_key = require_secret("BINANCE_API_KEY")
    api_secret = require_secret("BINANCE_API_SECRET")
    process_lock = ProcessFileLock(config.data_dir / "trader.lock")
    process_lock.acquire()
    try:
        with SQLiteStateStore(config.data_dir / "state.sqlite3") as store:
            timeout = httpx.Timeout(10.0, connect=5.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                serverchan_sendkey = optional_secret("SERVERCHAN_SENDKEY")
                notifier = (
                    ServerChanNotifier(
                        client=client,
                        sendkey=serverchan_sendkey,
                    )
                    if serverchan_sendkey is not None
                    else None
                )
                if notifier is None:
                    logger.warning(
                        "SERVERCHAN_SENDKEY 未设置，整轮失败通知已停用"
                    )

                exchange = BinanceFuturesGateway(
                    client=client,
                    api_key=api_key,
                    api_secret=api_secret,
                )
                universe = UniverseCatalog(
                    exchange_info=exchange,
                )
                execution = ExecutionCoordinator(
                    store=store,
                    exchange=exchange,
                )
                if config.pause_dca:
                    logger.warning(
                        "PNL_PAUSE_DCA 已启用：暂停 ADD_T2 / ADD_T3 加仓，保留 OPEN_T1 开仓及所有平仓"
                    )
                symbol_reviews = SymbolReviewExecutor(
                    store=store,
                    exchange=exchange,
                    execution=execution,
                    allow_dca=not config.pause_dca,
                )
                batch_source = ReconciledReviewBatchSource(
                    store=store,
                    positions=exchange,
                    signals=universe,
                    trades=exchange,
                )
                review_runs = ReviewRunCoordinator(
                    store=store,
                    execution=execution,
                    symbol_reviews=symbol_reviews,
                    batch_source=batch_source,
                    exchange=exchange,
                )

                stop_event = asyncio.Event()
                loop = asyncio.get_running_loop()
                for shutdown_signal in (signal.SIGINT, signal.SIGTERM):
                    loop.add_signal_handler(shutdown_signal, stop_event.set)
                scheduler = PeriodicReviewScheduler(
                    review_runs=review_runs,
                    notifier=notifier,
                )
                await scheduler.run_until_stopped(stop_event)
    finally:
        process_lock.release()

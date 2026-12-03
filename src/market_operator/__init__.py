"""Market Operator v4.0 — Minimal Pure-OHLC Cross-Market Unified-Collateral Orthogonal Penta-Core System.

Official Core Exports:
  - `DualCoreConfig`, `DualStrategyParams`, `SubLedgerConfig`, `load_dual_config`, `DEFAULT_DUAL_CONFIG`
  - `CoreSignal`, `prepare_ohlc_series`, `compute_impulse_dominance`, `compute_conviction_multiplier`,
    `scan_kinetic_signals`, `evaluate_elastic_signal`, `scan_cohesive_leader_lag_signals`, `scan_cascade_signals`
  - `run_single_subledger_replay`, `run_dual_subledger_replay`, `run_unified_multipillar_replay`
  - `DualCoreRunner`, `build_dual_runner`
"""

from .dual_config import DEFAULT_DUAL_CONFIG, DualCoreConfig, DualStrategyParams, SubLedgerConfig, load_dual_config
from .dual_ledger import (
    run_dual_subledger_replay,
    run_single_subledger_replay,
    run_unified_multipillar_replay,
)
from .dual_runner import DualCoreRunner, build_dual_runner
from .dual_signals import (
    CoreSignal,
    compute_conviction_multiplier,
    compute_impulse_dominance,
    evaluate_elastic_signal,
    prepare_ohlc_series,
    scan_cascade_signals,
    scan_cohesive_leader_lag_signals,
    scan_kinetic_signals,
)

__version__ = "4.0.0"

__all__ = [
    "__version__",
    "DEFAULT_DUAL_CONFIG",
    "DualCoreConfig",
    "DualStrategyParams",
    "SubLedgerConfig",
    "load_dual_config",
    "CoreSignal",
    "prepare_ohlc_series",
    "compute_impulse_dominance",
    "compute_conviction_multiplier",
    "scan_kinetic_signals",
    "evaluate_elastic_signal",
    "scan_cohesive_leader_lag_signals",
    "scan_cascade_signals",
    "run_single_subledger_replay",
    "run_dual_subledger_replay",
    "run_unified_multipillar_replay",
    "DualCoreRunner",
    "build_dual_runner",
]

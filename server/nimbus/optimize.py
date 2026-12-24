"""Suite optimization: selecting compatible evaluation history.

The implementation lives in :mod:`nimbus.evals.optimize`; this module
re-exports it so callers can import from the top level of the package.
"""

from nimbus.evals.optimize import OptimizeError, select_compatible_history

__all__ = ["OptimizeError", "select_compatible_history"]

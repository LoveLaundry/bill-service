"""ll_common — shared internals for the LoveLaundry services.

Canonical source lives in ``system-manegment/ll_common`` and is vendored
into each service by ``scripts/sync_ll_common.sh``. Service modules keep
their historical import paths via thin re-export shims.
"""

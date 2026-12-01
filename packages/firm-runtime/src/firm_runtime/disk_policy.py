"""When a machine's disk counts as low: the one calculation every disk consumer shares."""

# The host observer samples machine resources this often, in seconds.
RESOURCE_INTERVAL = 60.0
LOW_DISK_FRACTION = 0.85  # used/total at or above this is low_disk.
# A low disk recovers only below this, so one sample near the line does not flap.
DISK_RECOVERY_FRACTION = 0.80
# The host is the owner's own large disk, where a fraction fires with hundreds of GB left.
HOST_LOW_DISK_FREE_BYTES = 100 * 1000**3


def disk_state(sample, now=None):
    """One resource sample's disk state: free bytes, `low_disk` and staleness.

    With ``now`` it answers for the present: a reading older than three sampling
    intervals is stale, and a stale or unknown one (a missing used or total figure)
    never asserts low_disk; it reports that instead. Without ``now`` it answers for the
    moment of the sample, which is what a historical window wants: a firm that ended
    low must still read as low next week.
    """
    used, total = sample["disk_used_bytes"], sample["disk_total_bytes"]
    unknown = used is None or total is None or total <= 0
    stale = now is not None and now - sample["observed_at"] > 3 * RESOURCE_INTERVAL
    host = "machine" in sample.keys() and sample["machine"] == "host"
    low = not unknown and not stale and (
        total - used < HOST_LOW_DISK_FREE_BYTES if host else used / total >= LOW_DISK_FRACTION
    )
    return {
        "used_bytes": used,
        "total_bytes": total,
        "free_bytes": None if unknown else total - used,
        "low_disk": low,
        "observed_at": sample["observed_at"],
        "stale": stale,
        "unknown": unknown,
    }

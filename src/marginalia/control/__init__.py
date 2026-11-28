"""Agent-side cooperative kill and heartbeat controls."""

from marginalia.control.heartbeat import HeartbeatWriter, read_heartbeat
from marginalia.control.killswitch import KillSwitch, cleanup_partials

__all__ = ["HeartbeatWriter", "KillSwitch", "cleanup_partials", "read_heartbeat"]

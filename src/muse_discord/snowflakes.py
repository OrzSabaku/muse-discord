"""Discord timestamps in the epoch-second units used by the monitor."""

from datetime import UTC, datetime

from discord.utils import snowflake_time, time_snowflake


def snowflake_ts(message_id):
    try:
        return snowflake_time(int(message_id)).timestamp()
    except TypeError, ValueError, OverflowError, OSError:
        return 0.0


def first_snowflake(timestamp):
    # Discord truncates to milliseconds. fromtimestamp rounds to microseconds
    # and could otherwise move a polling cursor into the next millisecond.
    return time_snowflake(datetime.fromtimestamp(int(timestamp * 1000) / 1000, UTC))

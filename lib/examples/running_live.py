#!/usr/bin/env python3
"""Live running data while an activity records on the watch.

Start a run (or a treadmill run) on the watch, then:

    python examples/running_live.py
    python examples/running_live.py --simulate   # no hardware needed

Prints activity state changes, speed with pace, and an estimated distance. The
distance integrates speed over the time samples arrive here, so it is an
estimate and will not match the watch's own distance.
"""

import argparse
import asyncio
import logging
from typing import Optional

from garmin_ble import GarminBleError, Watch, metrics
from garmin_ble.logging import configure

#: Speed arrives about four times a second; print at most this often.
PRINT_EVERY_S = 1.0
#: A longer gap (a dropped link) is skipped rather than integrated.
MAX_GAP_S = 5.0
METERS_PER_KM = 1000


class Distance:
    """Integrates speed over arrival time. An estimate, not the watch's distance."""

    def __init__(self) -> None:
        self.meters = 0.0
        self._last: Optional[metrics.RunningSpeed] = None

    def add(self, reading: metrics.RunningSpeed) -> None:
        if self._last is not None:
            gap = (reading.at - self._last.at).total_seconds()
            if 0 < gap <= MAX_GAP_S:
                self.meters += self._last.speed_mps * gap
        self._last = reading

    def reset(self) -> None:
        self.meters = 0.0
        self._last = None


async def main(simulate: bool) -> None:
    configure(level=logging.INFO)

    session = Watch.simulated() if simulate else Watch.discover()
    async with session as watch:
        print(f"Connected to {watch.info.name}. Start a run on the watch. Ctrl+C to stop.\n")

        # Raises ServiceUnavailable if the watch does not offer these alerts.
        await watch.subscribe(metrics.ACTIVITY_STATE, metrics.RUNNING_SPEED)

        # The first state push follows the subscribe answer closely, so it may already be cached.
        state = watch.latest(metrics.ACTIVITY_STATE)
        if state is not None:
            print(f"activity: {state}")

        distance = Distance()
        printed_at = None

        async for reading in watch.stream_all(metrics.ACTIVITY_STATE, metrics.RUNNING_SPEED):
            if isinstance(reading, metrics.ActivityState):
                if reading != state:
                    if reading.active and not (state and state.active):
                        distance.reset()
                    print(f"activity: {reading}")
                    state = reading
                continue

            distance.add(reading)
            if printed_at is None or (reading.at - printed_at).total_seconds() >= PRINT_EVERY_S:
                km = distance.meters / METERS_PER_KM
                print(f"{reading}  distance ~{km:.2f} km (estimate)")
                printed_at = reading.at


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--simulate", action="store_true", help="use an in-process watch")
    args = parser.parse_args()
    try:
        asyncio.run(main(args.simulate))
    except KeyboardInterrupt:
        print("\nExiting...")
    except GarminBleError as exc:
        print(f"\n{exc}")

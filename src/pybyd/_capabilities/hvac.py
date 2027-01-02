"""HVAC (climate control) capability."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pybyd._constants import DEFAULT_TEMP_OFFSET_C, minutes_to_time_span
from pybyd._state_engine import ProjectionSpec
from pybyd.exceptions import BydEndpointNotSupportedError, BydError
from pybyd.models.control import ClimateScheduleParams, ClimateStartParams
from pybyd.models.hvac import (
    AcSwitch,
    AirConditioningMode,
    HvacOverallStatus,
    HvacWindMode,
    HvacWindPosition,
)
from pybyd.models.realtime import AirCirculationMode, SeatHeatVentState, StearingWheelHeat

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pybyd._state_engine import VehicleSnapshot


# Manual mode needs a fan level, without one the fan stays at its lowest.
_MANUAL_FAN_LEVEL = 3


class HvacCapability:
    """HVAC start/stop/schedule commands with projection support."""

    def __init__(
        self,
        *,
        start_fn: Callable[..., Awaitable[Any]],
        stop_fn: Callable[..., Awaitable[Any]],
        schedule_fn: Callable[..., Awaitable[Any]],
        vin: str,
        execute_command: Callable[..., Awaitable[None]],
        get_state: Callable[[], VehicleSnapshot] | None = None,
        refresh_fn: Callable[[], Awaitable[Any]] | None = None,
        available: bool | None = True,
        front_defrost_fn: Callable[..., Awaitable[Any]] | None = None,
        electric_defrost_fn: Callable[..., Awaitable[Any]] | None = None,
        front_wiper_heat_fn: Callable[..., Awaitable[Any]] | None = None,
        front_defrost_available: bool | None = False,
        electric_defrost_available: bool | None = False,
        front_wiper_heat_available: bool | None = False,
    ) -> None:
        self._start_fn = start_fn
        self._stop_fn = stop_fn
        self._schedule_fn = schedule_fn
        self._vin = vin
        self._execute = execute_command
        self._get_state = get_state
        self._refresh_fn = refresh_fn
        self._available = available
        self._front_defrost_fn = front_defrost_fn
        self._electric_defrost_fn = electric_defrost_fn
        self._front_wiper_heat_fn = front_wiper_heat_fn
        self._front_defrost_available = front_defrost_available
        self._electric_defrost_available = electric_defrost_available
        self._front_wiper_heat_available = front_wiper_heat_available

    @property
    def available(self) -> bool:
        return bool(self._available)

    @property
    def front_defrost_available(self) -> bool:
        return bool(self._front_defrost_available)

    @property
    def electric_defrost_available(self) -> bool:
        return bool(self._electric_defrost_available)

    @property
    def front_wiper_heat_available(self) -> bool:
        return bool(self._front_wiper_heat_available)

    @property
    def temp_offset(self) -> float:
        """°C offset of the 1-17 scale, from the last HVAC status if known."""
        hvac = self._get_state().hvac if self._get_state is not None else None
        return hvac.temp_offset if hvac is not None else DEFAULT_TEMP_OFFSET_C

    @property
    def temp_range(self) -> tuple[float, float]:
        """Settable temperature range in °C."""
        offset = self.temp_offset
        return offset + 1, offset + 17

    def _ensure_available(self) -> None:
        if not self.available:
            raise BydEndpointNotSupportedError(
                f"HVAC capability not supported for VIN {self._vin}",
                code="capability_unsupported",
                endpoint="hvac",
            )

    async def start(
        self,
        temperature: float = 21.0,
        duration: int = 20,
        cycle_mode: int | None = None,
        fan_level: int | None = None,
        wind_mode: int | None = None,
        compressor: bool | None = None,
    ) -> None:
        """Start climate control, or change the settings of a running session.

        Parameters
        ----------
        temperature
            Target temperature in °C (15-31, or the vehicle's reported
            range when it differs, eg 17-33 on the HAN).
        duration
            Run duration in minutes (10/15/20/25/30).
        cycle_mode
            Air source: ``1`` = fresh (outside) air, ``2`` = recirculate.
            ``None`` keeps the current setting while climate is running,
            otherwise recirculate (the BYD app's default).
        fan_level
            Fan speed ``1``-``7``.  ``None`` keeps the current speed while
            climate is running, otherwise lets the car pick.  A level is
            sent in manual A/C mode, as some cars ignore it in auto; air
            then goes to face and feet, unless a running manual session
            already uses other vents.
        wind_mode
            Vents to use, ``1``-``5`` (see
            :class:`~pybyd.models.hvac.HvacWindMode`).  Sent in manual
            mode.  ``None`` keeps the vents of a running manual session.
        compressor
            ``False`` runs the fan only, sent in manual mode.  ``True``
            turns the A/C back on.  ``None`` keeps the setting of a
            running manual session, otherwise the car turns it on.

        ``wind_mode`` and ``compressor`` are only confirmed on a Dolphin
        Surf.  Both use fan level 3 when no level is given or reported.

        While climate is running and only the temperature changes, the
        command is sent as a setpoint adjustment, so the running session
        and its auto-off timer are kept and ``duration`` is not applied.
        """
        self._ensure_available()
        if fan_level is not None and not 1 <= fan_level <= 7:
            raise ValueError(f"fan_level must be 1-7, got {fan_level}")
        if wind_mode is not None and not 1 <= wind_mode <= 5:
            raise ValueError(f"wind_mode must be 1-5, got {wind_mode}")
        time_span = minutes_to_time_span(duration)

        hvac = self._get_state().hvac if self._get_state is not None else None
        if hvac is None and self._refresh_fn is not None:
            # The temperature scale depends on the car's reported range
            # (15-31 or 17-33); without it a 17-33 car gets 2 °C too much.
            try:
                hvac = await self._refresh_fn()
            except BydError:
                hvac = None
        temp_offset = hvac.temp_offset if hvac is not None else DEFAULT_TEMP_OFFSET_C

        # OPENAIR resends every setting, so a setpoint change on a running
        # session would otherwise reset recirculation and fan speed (#64).
        air_set: str | None = None
        needs_manual = wind_mode is not None or compressor is False
        manual = fan_level is not None or needs_manual
        vents = HvacWindMode.FACE_FOOT if wind_mode is None else HvacWindMode(wind_mode)
        ac_switch: AcSwitch | None = None
        if compressor is not None:
            ac_switch = AcSwitch.ON if compressor else AcSwitch.OFF
        if hvac is not None and hvac.status == HvacOverallStatus.ON:
            current_cycle = (
                int(hvac.cycle_choice)
                if hvac.cycle_choice in (AirCirculationMode.EXTERNAL, AirCirculationMode.INTERNAL)
                else None
            )
            current_fan = (
                int(hvac.wind_position)
                if hvac.wind_position is not None and 1 <= int(hvac.wind_position) <= 7
                else None
            )
            # airSet "14" adjusts only the setpoint; null restarts the
            # session and its auto-off timer, as the app does (#20).
            if (
                cycle_mode in (None, current_cycle)
                and fan_level in (None, current_fan)
                and wind_mode in (None, hvac.wind_mode)
                and compressor in (None, hvac.is_compressor_on)
            ):
                air_set = "14"
            # A restart must not drop a manual session back to auto.  The
            # vents of an auto session were picked by the car, so only a
            # manual session's are kept.
            if hvac.air_conditioning_mode == AirConditioningMode.MANUAL:
                manual = True
                if wind_mode is None and hvac.wind_mode is not None and hvac.wind_mode >= HvacWindMode.FACE:
                    vents = hvac.wind_mode
                # A new start without acSwitch turns the compressor on.
                if compressor is None and hvac.is_compressor_on is False:
                    ac_switch = AcSwitch.OFF
            if cycle_mode is None:
                cycle_mode = current_cycle
            if fan_level is None:
                fan_level = current_fan
        if cycle_mode is None:
            cycle_mode = 2
        if needs_manual and fan_level is None:
            fan_level = _MANUAL_FAN_LEVEL
        # Manual mode without a level would leave the fan at its lowest.
        manual = manual and fan_level is not None
        if ac_switch == AcSwitch.OFF and not manual:
            ac_switch = None
        ac_mode = AirConditioningMode.MANUAL if manual else AirConditioningMode.AUTO

        params = ClimateStartParams(
            temperature=temperature,
            time_span=time_span,
            temp_offset=temp_offset,
            cycle_mode=cycle_mode,
            wind_level=fan_level,
            air_conditioning_mode=ac_mode,
            wind_mode=vents if manual else None,
            ac_switch=ac_switch,
            air_set=air_set,
        )
        specs = [
            ProjectionSpec("hvac", "status", HvacOverallStatus.ON),
            ProjectionSpec("hvac", "main_setting_temp_new", temperature),
        ]
        if cycle_mode in (AirCirculationMode.EXTERNAL, AirCirculationMode.INTERNAL):
            specs.append(ProjectionSpec("hvac", "cycle_choice", AirCirculationMode(cycle_mode)))
        if fan_level is not None:
            specs.append(ProjectionSpec("hvac", "wind_position", HvacWindPosition(fan_level)))
        if manual:
            specs.append(ProjectionSpec("hvac", "air_conditioning_mode", AirConditioningMode.MANUAL))
            specs.append(ProjectionSpec("hvac", "wind_mode", vents))
        if compressor is not None:
            specs.append(ProjectionSpec("hvac", "ac_switch", AcSwitch.ON if compressor else AcSwitch.OFF))

        async def _cmd() -> Any:
            return await self._start_fn(self._vin, params=params)

        await self._execute(_cmd, specs)

    async def stop(self) -> None:
        """Stop climate control (including seat/steering heat)."""
        self._ensure_available()
        specs = [
            ProjectionSpec("hvac", "status", HvacOverallStatus.OFF),
            ProjectionSpec("hvac", "main_seat_heat_state", SeatHeatVentState.OFF),
            ProjectionSpec("hvac", "copilot_seat_heat_state", SeatHeatVentState.OFF),
            ProjectionSpec("hvac", "main_seat_ventilation_state", SeatHeatVentState.OFF),
            ProjectionSpec("hvac", "copilot_seat_ventilation_state", SeatHeatVentState.OFF),
            ProjectionSpec("hvac", "steering_wheel_heat_state", StearingWheelHeat.OFF),
            ProjectionSpec("realtime", "main_seat_heat_state", SeatHeatVentState.OFF),
            ProjectionSpec("realtime", "copilot_seat_heat_state", SeatHeatVentState.OFF),
            ProjectionSpec("realtime", "main_seat_ventilation_state", SeatHeatVentState.OFF),
            ProjectionSpec("realtime", "copilot_seat_ventilation_state", SeatHeatVentState.OFF),
            ProjectionSpec("realtime", "steering_wheel_heat_state", StearingWheelHeat.OFF),
        ]

        async def _cmd() -> Any:
            return await self._stop_fn(self._vin)

        await self._execute(_cmd, specs)

    async def set_front_defrost(self, on: bool) -> None:
        """Turn front defrost on or off, when functionNo 1018 is present."""
        await self._set_auxiliary(
            self._front_defrost_fn,
            self._front_defrost_available,
            on=on,
            feature="front defrost",
            endpoint="hvac.front_defrost",
        )

    async def set_electric_defrost(self, on: bool) -> None:
        """Turn electric/rear defrost on or off, when functionNo 1019 is present."""
        await self._set_auxiliary(
            self._electric_defrost_fn,
            self._electric_defrost_available,
            on=on,
            feature="electric defrost",
            endpoint="hvac.electric_defrost",
        )

    async def set_front_wiper_heat(self, on: bool) -> None:
        """Turn front wiper heating on or off, when functionNo 1033 is present."""
        await self._set_auxiliary(
            self._front_wiper_heat_fn,
            self._front_wiper_heat_available,
            on=on,
            feature="front wiper heat",
            endpoint="hvac.front_wiper_heat",
        )

    async def _set_auxiliary(
        self,
        command_fn: Callable[..., Awaitable[Any]] | None,
        available: bool | None,
        *,
        on: bool,
        feature: str,
        endpoint: str,
    ) -> None:
        if not available or command_fn is None:
            raise BydEndpointNotSupportedError(
                f"{feature} capability not supported for VIN {self._vin}",
                code="capability_unsupported",
                endpoint=endpoint,
            )

        async def _cmd() -> Any:
            return await command_fn(self._vin, enable=on)

        await self._execute(_cmd, [])

    async def schedule(self, params: ClimateScheduleParams) -> None:
        """Schedule climate control.

        Parameters
        ----------
        params
            Pre-built schedule parameters (create/modify/remove).
        """
        self._ensure_available()

        async def _cmd() -> Any:
            return await self._schedule_fn(self._vin, params=params)

        # Scheduling doesn't change observable state immediately
        await self._execute(_cmd, [])

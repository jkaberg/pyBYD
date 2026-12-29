"""HVAC / climate control status model."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, ClassVar

from pydantic import model_validator

from pybyd._constants import celsius_to_scale, temp_offset_from_range
from pybyd.models._base import COMMON_KEY_ALIASES, BydBaseModel, BydEnum, is_temp_sentinel
from pybyd.models.realtime import AirCirculationMode, AirRunState, SeatHeatVentState, StearingWheelHeat

__all__ = [
    "AcSwitch",
    "AirConditioningMode",
    "HvacOverallStatus",
    "HvacStatus",
    "HvacWindMode",
    "HvacWindPosition",
    "celsius_to_scale",
]


class AcSwitch(BydEnum):
    """A/C button setting (ON = A/C, OFF = fan only), separate from the
    overall ``HvacOverallStatus``. Remembered while the climate is off."""

    UNKNOWN = -1
    OFF = 1
    ON = 2


class HvacOverallStatus(BydEnum):
    """Overall HVAC on/off status."""

    UNKNOWN = -1
    ON = 1
    OFF = 2


class AirConditioningMode(BydEnum):
    """A/C control mode."""

    UNKNOWN = -1
    OFF = 0
    AUTO = 1
    MANUAL = 2


class HvacWindMode(BydEnum):
    """Airflow direction (which vents blow)."""

    UNKNOWN = -1
    OFF = 0
    FACE = 1
    FACE_FOOT = 2
    FOOT = 3
    FOOT_DEFROST = 4
    DEFROST = 5


class HvacWindPosition(BydEnum):
    """Fan speed, 1 (lowest) to 7 (highest)."""

    UNKNOWN = -1
    OFF = 0
    POSITION_1 = 1
    POSITION_2 = 2
    POSITION_3 = 3
    POSITION_4 = 4
    POSITION_5 = 5
    POSITION_6 = 6
    POSITION_7 = 7


class HvacStatus(BydBaseModel):
    """Current HVAC / climate control state."""

    _KEY_ALIASES: ClassVar[dict[str, str]] = {
        **COMMON_KEY_ALIASES,
        "cycleModel": "cycleChoice",
    }

    _SENTINEL_RULES: ClassVar[dict[str, Callable[..., bool]]] = {
        "main_setting_temp_new": is_temp_sentinel,
        "copilot_setting_temp_new": is_temp_sentinel,
        "temp_in_car": is_temp_sentinel,
        "temp_out_car": is_temp_sentinel,
    }

    # --- A/C state ---
    ac_switch: AcSwitch | None = None
    """A/C button setting, not whether the climate runs: on the Seal it
    stays ``ON`` with the climate off and reads ``OFF`` in fan-only mode
    (issue #20). Use :attr:`status` / :attr:`air_run_state` for running."""
    status: HvacOverallStatus | None = None
    """Overall HVAC status."""
    air_conditioning_mode: AirConditioningMode | None = None
    """A/C mode (auto / manual)."""
    wind_mode: HvacWindMode | None = None
    """Airflow direction."""
    wind_position: HvacWindPosition | None = None
    """Fan speed (1-7)."""
    cycle_choice: AirCirculationMode | None = None
    """Air circulation mode (external / internal)."""
    air_run_state: AirRunState | None = None
    """Whether the A/C is running, same scale as ``status``."""

    # --- Temperature ---
    main_setting_temp: float | None = None
    """Driver-side set temperature on BYD scale (1-17)."""
    main_setting_temp_new: float | None = None
    """Driver-side set temperature (deg C, precise). Sentinel ``-129`` -> ``None``."""
    copilot_setting_temp: float | None = None
    """Passenger-side set temperature on BYD scale (1-17)."""
    copilot_setting_temp_new: float | None = None
    """Passenger-side set temperature (deg C, precise). Sentinel ``-129`` -> ``None``."""
    temp_in_car: float | None = None
    """Interior temperature (deg C). Sentinel ``-129`` -> ``None``."""
    temp_out_car: float | None = None
    """Exterior temperature (deg C)."""
    whether_support_adjust_temp: int | None = None
    """1 = dual-zone temperature adjustment supported."""
    vde_temp_range_min: float | None = None
    """Lowest settable temperature (deg C), eg 17 on the HAN."""
    vde_temp_range_max: float | None = None
    """Highest settable temperature (deg C), eg 33 on the HAN."""

    # --- Defrost ---
    front_defrost_status: int | None = None
    """Front defrost status (0=off, 1=on)."""
    electric_defrost_status: int | None = None
    """Rear (electric) defrost status (0=off, 1=on)."""
    wiper_heat_status: int | None = None
    """Wiper heater status (0=off)."""

    # --- Seat heating / ventilation ---
    main_seat_heat_state: SeatHeatVentState | None = None
    main_seat_ventilation_state: SeatHeatVentState | None = None
    copilot_seat_heat_state: SeatHeatVentState | None = None
    copilot_seat_ventilation_state: SeatHeatVentState | None = None
    steering_wheel_heat_state: StearingWheelHeat | None = None
    lr_seat_heat_state: SeatHeatVentState | None = None
    lr_seat_ventilation_state: SeatHeatVentState | None = None
    rr_seat_heat_state: SeatHeatVentState | None = None
    rr_seat_ventilation_state: SeatHeatVentState | None = None

    # --- Rapid temperature changes ---
    rapid_increase_temp_state: int | None = None
    rapid_decrease_temp_state: int | None = None

    # --- Refrigerator ---
    refrigerator_state: int | None = None
    refrigerator_door_state: int | None = None

    # --- Air quality ---
    pm: float | None = None
    """PM2.5 reading."""
    pm25_state_out_car: float | None = None
    """Exterior PM2.5 level."""

    @property
    def is_ac_on(self) -> bool:
        """Whether the A/C is currently on."""
        if self.status is None:
            return False
        try:
            return int(self.status) == int(HvacOverallStatus.ON)
        except (TypeError, ValueError):
            return False

    @property
    def is_compressor_on(self) -> bool | None:
        """Whether the A/C button is on, ``None`` when not reported.

        This is the setting, kept while the climate is off; pair it with
        :attr:`is_ac_on` to know if the compressor may actually run.
        """
        if self.ac_switch is None or self.ac_switch == AcSwitch.UNKNOWN:
            return None
        return self.ac_switch == AcSwitch.ON

    @property
    def temp_offset(self) -> float:
        """°C offset of this vehicle's 1-17 temperature scale."""
        return temp_offset_from_range(self.vde_temp_range_min, self.vde_temp_range_max)

    @property
    def interior_temp_available(self) -> bool:
        """Whether interior temperature reading is valid."""
        return self.temp_in_car is not None

    @property
    def is_steering_wheel_heating(self) -> bool | None:
        """Whether steering wheel heating is active.

        Returns ``None`` when the state is unknown.
        """
        if self.steering_wheel_heat_state in (None, StearingWheelHeat.NO_DATA):
            return None
        return self.steering_wheel_heat_state == StearingWheelHeat.ON

    @model_validator(mode="before")
    @classmethod
    def _unwrap_status_now(cls, values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        status_now = values.get("statusNow")
        if isinstance(status_now, dict):
            aliases: dict[str, str] = getattr(cls, "_KEY_ALIASES", {})
            return BydBaseModel._clean_dict(status_now, aliases)
        return values

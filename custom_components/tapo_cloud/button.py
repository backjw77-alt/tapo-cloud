"""Button platform: turn a pan/tilt camera a little in one direction.

The motorMove request follows https://github.com/noriellecruz/ontapo (MIT).
"""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import TPLinkCloudError
from .const import DOMAIN
from .coordinator import TapoCloudCoordinator
from .entity import TapoCloudEntity

# Relative motor steps per press: 10 is a nudge, 150 a large sweep.
STEP = 30
# key: (name, icon, x, y)
MOVES = {
    "left": ("Turn left", "mdi:chevron-left", -STEP, 0),
    "right": ("Turn right", "mdi:chevron-right", STEP, 0),
    "up": ("Turn up", "mdi:chevron-up", 0, STEP),
    "down": ("Turn down", "mdi:chevron-down", 0, -STEP),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: TapoCloudCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    @callback
    def _sync_entities() -> None:
        new = [
            device_id
            for device_id, device in (coordinator.data or {}).items()
            if device.is_camera and device_id not in known
        ]
        known.update(new)
        if new:
            async_add_entities(
                TapoCloudMoveButton(coordinator, device_id, key)
                for device_id in new
                for key in MOVES
            )

    _sync_entities()
    entry.async_on_unload(coordinator.async_add_listener(_sync_entities))


class TapoCloudMoveButton(TapoCloudEntity, ButtonEntity):
    """One press turns the camera one step."""

    def __init__(
        self, coordinator: TapoCloudCoordinator, device_id: str, key: str
    ) -> None:
        super().__init__(coordinator, device_id)
        self._attr_name, self._attr_icon, self._x, self._y = MOVES[key]
        self._attr_unique_id = f"{device_id}_move_{key}"

    @property
    def available(self) -> bool:
        # Like the live view: the device list can wrongly say offline.
        return self.coordinator.last_update_success and self.device is not None

    async def async_press(self) -> None:
        device = self.device
        if device is None:
            raise HomeAssistantError("The camera is not on the account")
        try:
            await self.coordinator.bridge.async_move_camera(
                device.info, self._x, self._y
            )
        except TPLinkCloudError as err:
            raise HomeAssistantError(f"The camera did not turn: {err}") from err
